# Browser previews

Agents deliver a running HTML/frontend preview as a URL in their Herdr pane.
Ctrl+click opens it in the laptop's normal browser through SSH. The dev server
and project files remain inside the container. The integration supports the
saved SSH machines created by `agent-env`, including their jump hosts and keys.

## Install

As the regular user on the laptop:

```bash
./setup-agent.sh install-previews
agent-env open NAME
```

The base-image recipe includes the same installation for container users.
Existing environments can install it from an updated Factory checkout with
`./setup-agent.sh install-previews`. Preserve unrelated checkout changes when
updating. The command links the Factory-owned `factory.previews` Herdr plugin and
`factory-preview`, and installs the `browser-preview` skill. The transport uses
Python standard-library code and the system OpenSSH client; it downloads no
backend executable or Python dependencies. On the graphical laptop it also
enables `factory-previews.service` for the graphical login session. It does not edit Herdr's config, keys or tab bar.

`config/agent-previews.md` is inserted as a managed block into each harness's
active global instructions, honoring `CODEX_HOME` and `PI_CODING_AGENT_DIR`.
Other instructions are preserved and backed up privately under Factory's state
directory before a change. Codex loads the pointer in new sessions; Pi also
reloads resources/instructions with `/reload`.

## Delivery and links

The shared skill makes preview delivery part of creating a user-facing HTML
artifact or frontend. The agent starts or reuses an appropriate development
server, verifies its page, and calls `factory-preview URL`. A successful call
means the laptop has acknowledged a ready mapping. It then gives that URL to
the user. A disconnected client or failed server is reported as a failure,
rather than a ready preview.

The visible loopback URL belongs to the originating container. Open it with
Ctrl+click **in that container's Herdr pane**: the handler resolves its mapping
and opens the actual laptop URL. If two projects use the same remote port, the
second can receive a different laptop port automatically. Paths, queries and
fragments are preserved. Copying a contextual URL directly into a browser skips
the handler and may reach another project's port.

SSH forwards TCP, so relative assets and WebSockets work without an HTTP proxy
or subpath rewrite. Development servers that hard-code an external origin may
still need their usual project configuration. The laptop browser runs the page's
JavaScript as normal. The current client flow targets a graphical Linux laptop;
`agent-env`'s headless local-host mode does not start a browser transport.

Keep a preview's server running while the user reviews it. The agent can stop
its own obsolete server and remove that mapping with `factory-preview --stop URL`.
`agent-env remove` tears down that client's preview connection before deleting
the container. No preview port is bound to the LAN or published to the internet.

## Transport and lifecycle

The transport is Factory-owned Python in `plugins/previews/transport.py`.
Each selected environment has one reconnecting SSH connection. The remote helper
publishes explicit desired ports over bounded JSON messages; the laptop creates
OpenSSH forwards bound to `127.0.0.1`, targeting the container's `localhost`.
The HTTP readiness check uses `localhost` too, so servers listening on either
IPv4 (`127.0.0.1`) or IPv6 (`::1`) work with their default loopback binding.
Each new forwarded connection resolves the destination again, so restarting a
dev server does not require recreating its preview mapping.
Busy laptop ports receive another free port. OpenSSH uses the saved alias/key/jump
host, checks known host keys strictly, and disables agent forwarding, X11
forwarding and local commands. There is no HTTP proxy or public tunnel.

Messages are limited to 16 KiB, state/command output to 64 KiB, mappings to 32 per
connection, and browser launches to five per ten seconds. Only canonical
loopback HTTP(S) URLs on nonprivileged ports are accepted. Browser dispatch must
match an active mapping and preserves its path, query and fragment. Arguments
are passed without a local shell; the fixed remote command is shell-quoted.

Private state lives under the Herdr plugin's `native-v1/` directory (0700,
atomic 0600 files). Session heartbeats prevent stale files from reporting ready
previews; a successful registration requires an acknowledged mapping. Process
start identities protect shutdown from PID reuse. SSH subprocesses and their
own process groups are cleaned up on exit. Logs are bounded and omit URL bodies
and credentials.

`agent-env open/new` synchronizes only the Factory-owned preview scripts and
manifest to the existing target plugin, then starts its connection. The laptop's
`factory-previews.service` restores selected, enabled connections after graphical
login and supervises them. It is independent of Herdr client detach/reattach and
server restarts. The native protocol reconnects after interrupted SSH sessions.
The Herdr startup hook is an additional idempotent restore path.

Useful diagnostics on the laptop or inside the container:

```bash
factory-preview --status
```

On the laptop:

```bash
systemctl --user status factory-previews.service
journalctl --user -u factory-previews.service
```

`factory-preview --detach MACHINE_ID` removes a selected preview connection;
`agent-env open NAME` attaches it again. `agent-env remove` detaches before
removing the container. Stopping `factory-previews.service` closes native
connections while preserving their selections for the next start.

The installer migrates registered remote ports and removes the previous
third-party backend, its owned processes, sockets and executable cache. The
native transport has no compatibility dependency on that backend.

## Validation

Unit tests cover IPv4-only and IPv6-only HTTP readiness, URL and port boundaries, oversized and flooded messages, bounded
command input/output, literal browser arguments, busy-port remapping, process
identity checks, idempotent startup, private state permissions, registration
acknowledgements and preservation of global instructions. Tests never download a
backend executable.

The live native transport check used an isolated client and an ephemeral HTTP
server in a real Incus environment. A deliberately occupied laptop port forced
remapping. HTML, relative CSS, a backend API and a WebSocket upgrade/frame all
crossed the real SSH tunnel. The remote link-handler command reached a test
opener on the laptop with the mapped path/query/fragment intact. Killing only
the test SSH connection verified automatic reconnection, and removing the test
preview canceled its mapping. The fixture and test client were removed afterward.
The pre-existing port-8017 preview was also checked against its container: HTTP
200 and matching response content after migration.

The dual-stack transport was also checked in an Incus container with a Vite
project's unmodified `npm run dev` command. Vite listened only on `[::1]:5173`; HTML,
relative scripts and the HMR WebSocket reached the laptop through SSH. Restarting
Vite preserved the same URL and client connection without re-registering the
preview. An existing IPv4-only server remained reachable through the same
transport, with matching response content.
