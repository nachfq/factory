"""Preview protocol, SSH boundaries, lifecycle and instruction preservation."""
import importlib.util
import errno
import http.server
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'plugins/previews'))
import transport as t


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


preview = module('previews', ROOT / 'plugins/previews/preview.py')
installer = module('install_previews', ROOT / 'scripts/install-previews.py')


class PreviewTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.environment = patch.dict(os.environ, {'HERDR_PLUGIN_STATE_DIR': str(self.directory / 'state')})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_only_canonical_loopback_web_urls_are_allowed(self):
        for url in ['file:///tmp/a', 'javascript:alert(1)', 'http://example.org:3000/',
                    'http://localhost.evil:3000/', 'http://user:pass@localhost:3000/',
                    'http://localhost:22/', 'http://localhost:65536/', 'http://localhost:03000/',
                    'http://localhost:3000/\nOPEN 9999', 'http://localhost:3000/with space',
                    'http://localhost:3000/\\evil', 'http://localhost:3000/' + 'a'*4096]:
            with self.subTest(url=url[:70]), self.assertRaises(ValueError):
                t.validate_url(url)
        url = 'http://localhost:5173/report.html?name=a%20b#result'
        self.assertEqual(t.validate_url(url).geturl(), url)

    def test_unconnected_registration_never_reports_ready(self):
        with patch.object(t, 'probe'), self.assertRaisesRegex(RuntimeError, 'No preview client'):
            t.register('http://localhost:5173/')
        self.assertFalse((t.native_dir() / 'ports.json').exists())

    def probe_loopback_server(self, address, family):
        requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(200)
                self.send_header('Content-Length', '0')
                self.end_headers()

            def log_message(self, *args):
                pass

        class Server(http.server.ThreadingHTTPServer):
            address_family = family

            def server_bind(self):
                if family == socket.AF_INET6:
                    self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                super().server_bind()

        try:
            server = Server((address, 0), Handler)
        except OSError as error:
            if family == socket.AF_INET6 and error.errno in (errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL):
                self.skipTest('IPv6 loopback is unavailable')
            raise
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
        thread.start()
        try:
            for host in ('localhost', '127.0.0.1'):
                t.probe(f'http://{host}:{server.server_port}/health?query=1#fragment')
            self.assertEqual(requests, ['/health?query=1', '/health?query=1'])
        finally:
            server.shutdown()
            thread.join(timeout=2)
            server.server_close()

    def test_probe_reaches_ipv4_only_loopback_server(self):
        self.probe_loopback_server('127.0.0.1', socket.AF_INET)

    @unittest.skipUnless(socket.has_ipv6, 'IPv6 is unavailable')
    def test_probe_reaches_ipv6_only_loopback_server(self):
        self.probe_loopback_server('::1', socket.AF_INET6)

    def test_registration_waits_for_ack(self):
        with (patch.object(t, 'probe'), patch.object(t, 'sessions', return_value=[{}]),
              patch.object(t, 'ready_mapping', side_effect=[None, {'status': 'up'}]),
              patch.object(t.time, 'sleep')):
            self.assertEqual(t.register('http://localhost:5173/a'), 'http://localhost:5173/a')
        self.assertEqual(t.wanted(), [5173])

    def test_ports_reject_booleans_privileged_and_excessive_requests(self):
        for value in [[True], [22], [65536], '8000', list(range(5000, 5033))]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                t.ports(value)
        self.assertEqual(t.ports([8000, 8000, 5173]), [5173, 8000])

    def channel(self):
        left, right = socket.socketpair()
        reader = left.makefile('rb', buffering=0)
        writer = left.makefile('wb', buffering=0)
        channel = t.Channel(reader, writer)
        self.addCleanup(channel.close)
        for obj in [reader, writer, left, right]:
            self.addCleanup(obj.close)
        return channel, right

    def test_protocol_fragmentation_and_coalesced_messages(self):
        channel, peer = self.channel()
        peer.sendall(b'{"type":')
        self.assertEqual(channel.poll(0), [])
        peer.sendall(b'"hello"}\n{"type":"want","ports":[8000]}\n')
        self.assertEqual(channel.poll(0), [{'type': 'hello'}, {'type': 'want', 'ports': [8000]}])

    def test_oversized_unterminated_line_is_rejected_before_growing(self):
        channel, peer = self.channel()
        peer.sendall(b'X' * t.MAX_MESSAGE)
        with self.assertRaisesRegex(ValueError, 'size limit'):
            channel.poll(0)
        self.assertLessEqual(len(channel.buffer), t.MAX_MESSAGE)

    def test_protocol_rejects_arrays_and_floods(self):
        channel, peer = self.channel()
        peer.sendall(b'[]\n')
        with self.assertRaises(ValueError):
            channel.poll(0)
        channel, peer = self.channel()
        peer.sendall(b'{}\n' * 65)
        with self.assertRaisesRegex(ValueError, 'rate exceeded'):
            channel.poll(0)

    def test_busy_ports_are_remapped_and_removed_via_mux(self):
        mappings = {}
        with (patch.object(t, 'free_port', return_value=55123),
              patch.object(t, 'mux', side_effect=[False, True, True]) as mux):
            status = t.reconcile('/tmp/control', mappings, [8000])
            self.assertEqual(status, {'8000': {'local_port': 55123, 'status': 'up'}})
            self.assertEqual(t.reconcile('/tmp/control', mappings, []), {})
            self.assertEqual(mux.call_args_list[-1].args, ('/tmp/control', 'cancel', 55123, 8000))
        self.assertEqual(mappings, {})

    def test_browser_urls_require_mapping_and_preserve_path_query_fragment(self):
        self.assertEqual(t.mapped_url('http://localhost:8000/a?q=x#part', {8000: 55123}),
                         'http://127.0.0.1:55123/a?q=x#part')
        for url in ['http://evil.example:8000/', 'http://localhost:8001/', 'file:///tmp/a']:
            with self.assertRaises(ValueError):
                t.mapped_url(url, {8000: 55123})

    def test_browser_executes_literal_argument_without_shell(self):
        url = 'http://localhost:8000/$(touch${IFS}/tmp/not-executed)'
        with patch.dict(os.environ, {'FACTORY_PREVIEW_OPENER': '/fixture/opener'}), patch.object(t.subprocess, 'Popen') as popen:
            t.open_browser(url)
        self.assertEqual(popen.call_args.args[0], ['/fixture/opener', url])
        self.assertNotIn('shell', popen.call_args.kwargs)

    def test_ssh_disables_agent_x11_and_local_commands_and_pins_host_keys(self):
        options = t.ssh_options('/tmp/control')
        for value in ['ForwardAgent=no', 'ForwardX11=no', 'PermitLocalCommand=no',
                      'StrictHostKeyChecking=yes', 'ClearAllForwardings=yes']:
            self.assertIn(value, options)
        with patch.object(t.subprocess, 'run') as run:
            run.return_value.returncode = 0
            t.mux('/tmp/control', 'forward', 8000, 8001)
        self.assertIn('127.0.0.1:8000:localhost:8001', run.call_args.args[0])

    def test_stale_pid_cannot_kill_an_unrelated_process(self):
        machine = 'a'*32
        t.write_json(t.client_path(machine), {'pid': os.getpid(), 'token': 'wrong-start-time'})
        with patch.object(t.os, 'kill') as kill:
            t.stop_client(machine)
        kill.assert_not_called()

    def test_private_atomic_state_and_file_limit(self):
        path = t.native_dir() / 'sample.json'
        t.write_json(path, {'port': 8000})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        path.write_bytes(b'x' * (t.MAX_FILE + 1))
        with self.assertRaises(ValueError):
            t.read_json(path)

    def test_bounded_command_handles_input_and_rejects_large_output(self):
        code, output = t.command([sys.executable, '-c', 'import sys;sys.stdout.buffer.write(sys.stdin.buffer.read())'], input_data=b'hello')
        self.assertEqual((code, output), (0, b'hello'))
        with self.assertRaisesRegex(ValueError, 'size limit'):
            t.command([sys.executable, '-c', 'print("x"*70000)'])
        with self.assertRaises(TimeoutError):
            t.command([sys.executable, '-c', 'import time;time.sleep(5)'], timeout=0.1)

    def test_client_start_is_idempotent_and_stop_reaps_only_its_worker(self):
        script = self.directory/'worker.py'
        script.write_text('import time\ntime.sleep(20)\n')
        machine = 'a'*32
        t.start_client(machine, script)
        first = t.client_record(machine)
        self.assertTrue(t.alive(first))
        t.start_client(machine, script)
        self.assertEqual(t.client_record(machine)['pid'], first['pid'])
        t.stop_client(machine)
        self.assertFalse(t.alive(first))

    def test_guidance_is_idempotent_and_preserves_personal_instructions(self):
        original = 'Personal preferences stay here.\n'
        once = installer.guidance_content(original, 'Use the preview skill.')
        self.assertEqual(installer.guidance_content(once, 'Use the preview skill.'), once)
        self.assertTrue(installer.guidance_content(once, 'Updated pointer.').startswith(original))
        for malformed in ['<!-- factory:previews -->', '<!-- /factory:previews -->', once+once]:
            with self.assertRaises(RuntimeError):
                installer.guidance_content(malformed, 'replacement')

    def test_installer_preserves_overrides_and_never_downloads_a_backend(self):
        home = self.directory
        environment = {'HOME': str(home), 'XDG_STATE_HOME': str(home/'state'),
                       'CODEX_HOME': str(home/'codex'), 'PI_CODING_AGENT_DIR': str(home/'pi'),
                       'DISPLAY': '', 'WAYLAND_DISPLAY': ''}
        for target in [home/'codex/AGENTS.override.md', home/'pi/CLAUDE.md']:
            target.parent.mkdir(parents=True)
            target.write_text('Preserve these existing instructions.\n')
        with patch.dict(os.environ, environment), patch.object(installer.subprocess, 'run') as run:
            installer.install()
            installer.install()
            self.assertFalse(any(call.args[0][0] in ('curl', 'wget') for call in run.call_args_list))
            self.assertEqual((home/'.local/bin/factory-preview').resolve(), ROOT/'plugins/previews/preview.py')
            self.assertFalse((home/'codex/AGENTS.md').exists())
            self.assertTrue((home/'pi/CLAUDE.md').read_text().startswith('Preserve these existing instructions.\n'))
            command = home/'.local/bin/factory-preview'
            command.unlink()
            command.write_text('unrelated command')
            with self.assertRaises(RuntimeError):
                installer.install()


if __name__ == '__main__':
    unittest.main()
