#!/usr/bin/python3
"""Adapt Flutter's IDE protocol for iOS simulators on another Mac."""

import argparse
import asyncio
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import sys
import time
from urllib.parse import unquote, urlsplit, urlunsplit

SIMCTL = ("/usr/bin/xcrun", "simctl")
DEVICE_PREFIX = "mac-mini-ios:"
UUID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
SSH = ("/usr/bin/ssh", "-T", "-oBatchMode=yes", "-oConnectTimeout=5",
       "-oServerAliveInterval=10", "-oServerAliveCountMax=3")
RSYNC = ("/usr/bin/rsync", "-a", "--checksum", "--rsync-path=/usr/bin/rsync",
         "-e", shlex.join(SSH))
SSH_ALIAS = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")

class Settings:
    def __init__(self, values):
        self.project = Path(values["project"]).expanduser().resolve()
        self.sdk = self.project / ".fvm/flutter_sdk"
        self.host = values["host"]
        self.fallback_host = values.get("fallback_host")
        if not SSH_ALIAS.fullmatch(self.host) or (
            self.fallback_host and not SSH_ALIAS.fullmatch(self.fallback_host)
        ):
            raise ValueError("Use SSH config aliases for both connections.")
        if self.fallback_host == self.host:
            raise ValueError("The fallback SSH alias must be different from the primary alias.")
        self._selected_host = None
        self._checked_at = float("-inf")
        self._route_lock = None
        self.label = values.get("label", "Remote Mac")
        self.android = values.get("android", False)
        self.device_scope = values.get("devices", "used")
        if self.device_scope not in ("used", "booted", "all"):
            raise ValueError("devices must be used, booted, or all.")
        self.flavor = values.get("flavor")
        self.defines = values.get("dart_defines", [])
        self.app = values.get("app")
        if self.app and (Path(self.app).name != self.app or not self.app.endswith(".app")):
            raise ValueError("app must be a simulator .app name, without a directory.")
        self.bundle_id = values.get("bundle_id")
        self.remote_fvm = values.get("remote_fvm", "fvm/versions")
        key = hashlib.sha256(os.fsencode(self.project)).hexdigest()[:16]
        self.remote_cache = values.get("remote_cache", f"Library/Caches/flutter-remote-sim/{key}")
        for path in (self.remote_fvm, self.remote_cache):
            if not path or ".." in Path(path).parts:
                raise ValueError("Remote paths cannot be empty or contain '..'.")
        self.legacy_manifest = values.get("legacy_manifest", "")
        if self.legacy_manifest and not re.fullmatch(r"\.[A-Za-z0-9][A-Za-z0-9_.-]*", self.legacy_manifest):
            raise ValueError("legacy_manifest must be a hidden filename.")
        self.sync_roots = values.get("sync_roots", ["lib", "assets", "ios", "module", "packages"])
        self.overlay = Path(values["overlay"]).expanduser().resolve()

    def ssh(self, *args, host=None):
        return (*SSH, host or self.host, shlex.join(args))

    async def selected_host(self, *, refresh=False):
        if not self.fallback_host:
            return self.host
        if self._route_lock is None:
            self._route_lock = asyncio.Lock()
        async with self._route_lock:
            if not refresh and self._selected_host and time.monotonic() - self._checked_at < 2:
                return self._selected_host
            for host in (self.host, self.fallback_host):
                try:
                    await capture(
                        (*SSH, "-oConnectionAttempts=1", host, "/usr/bin/true"), timeout=2.5
                    )
                except (CommandError, asyncio.TimeoutError):
                    continue
                self._selected_host = host
                self._checked_at = time.monotonic()
                return host
            self._selected_host = None
            raise RuntimeError(f"SSH unavailable via {self.host} and {self.fallback_host}.")

    async def remote(self, *args, data=None, timeout=None, host=None):
        chosen = host or await self.selected_host()
        return await capture(self.ssh(*args, host=chosen), data, timeout)

    async def transfer(self, *args, destination, data=None):
        host = await self.selected_host()
        try:
            return await capture((*RSYNC, *args, f"{host}:{destination}"), data, timeout=240)
        except CommandError as error:
            if not self.fallback_host or error.returncode not in (10, 12, 30, 35, 255):
                raise
            alternate = await self.selected_host(refresh=True)
            if alternate == host:
                raise
            return await capture((*RSYNC, *args, f"{alternate}:{destination}"), data, timeout=240)

    @property
    def flutter(self):
        return str(self.sdk / "bin/flutter")


def wire(message):
    return (json.dumps([message], ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def send(message, stream=None):
    if stream is None:
        sys.stdout.buffer.write(wire(message))
        sys.stdout.buffer.flush()
    else:
        stream.write(wire(message))


def console(message, error=False):
    send({"event": "daemon.log", "params": {"log": message, "error": error}})


def messages(line):
    try:
        data = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []


class CommandError(RuntimeError):
    def __init__(self, returncode, message):
        super().__init__(message)
        self.returncode = returncode


async def capture(command, data=None, timeout=None):
    proc = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(data), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if proc.returncode is None:
            proc.kill()
        await proc.communicate()
        raise
    if proc.returncode:
        raise CommandError(
            proc.returncode,
            stderr.decode(errors="replace").strip() or f"{command[0]} exited {proc.returncode}",
        )
    return stdout


async def stdin_reader():
    reader = asyncio.StreamReader()
    await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    return reader


SIMULATOR_INVENTORY = r"""
import json, pathlib, plistlib, subprocess, sys
scope = sys.argv[1]
payload = json.loads(subprocess.check_output(
    ["/usr/bin/xcrun", "simctl", "list", "devices", "available", "--json"]
))
catalogs = {}
for group in payload["devices"].values():
    visible = []
    for device in group:
        if scope == "booted" and device.get("state") != "Booted":
            continue
        if scope == "used" and device.get("state") == "Shutdown":
            path = pathlib.Path(device["dataPath"]).parent
            catalog = path.parent / "device_set.plist"
            if catalog not in catalogs:
                try:
                    config = plistlib.loads(catalog.read_bytes()).get("DefaultDevices", {})
                    catalogs[catalog] = {guid for mapping in config.values()
                                         if isinstance(mapping, dict) for guid in mapping.values()}
                except (FileNotFoundError, plistlib.InvalidFileException):
                    catalogs[catalog] = set()
            if device["udid"] in catalogs[catalog]:
                try:
                    metadata = plistlib.loads((path / "device.plist").read_bytes())
                except (FileNotFoundError, plistlib.InvalidFileException):
                    continue
                if not (metadata.get("lastUsedAt") or device.get("lastBootedAt")):
                    continue
        visible.append(device)
    group[:] = visible
print(json.dumps(payload))
"""


async def simulators(settings):
    raw = await settings.remote("/usr/bin/python3", "-c", SIMULATOR_INVENTORY,
                                settings.device_scope, timeout=12)
    found = {}
    for runtime, devices in json.loads(raw)["devices"].items():
        if "SimRuntime.iOS-" not in runtime:
            continue
        version_id = runtime.split("SimRuntime.iOS-", 1)[1]
        numeric_version = re.match(r"\d+(?:-\d+){1,2}", version_id)
        version = numeric_version.group().replace("-", ".") if numeric_version else version_id
        for item in devices:
            guid = item["udid"]
            if UUID.fullmatch(guid) and item.get("isAvailable", True):
                found[guid] = (item["name"], version, item["state"])
    return found


def device_record(settings, guid, simulator):
    name, version, _state = simulator
    return {
        "id": DEVICE_PREFIX + guid,
        "name": f"{name} · {settings.label} · {guid[:6]}",
        "platform": "ios",
        # The IDE opens its own Device Hub when it foregrounds an iOS
        # emulator. Flutter on the Mini still sees the real simulator.
        "emulator": False,
        "category": "mobile",
        "platformType": "ios",
        "ephemeral": True,
        "sdk": f"iOS {version}",
        "supported": True,
    }


class Discovery:
    """Mirror additions and deletions while passing through the local daemon."""

    def __init__(self, settings):
        self.settings = settings
        self.records = {}
        self.enabled = False
        self.queries = set()
        self.android = AndroidDiscovery(settings) if settings.android else None

    async def poll(self):
        while True:
            try:
                updated = {DEVICE_PREFIX + key: device_record(self.settings, key, value)
                           for key, value in (await simulators(self.settings)).items()}
            except (RuntimeError, ValueError, OSError, asyncio.TimeoutError):
                # Preserve the last confirmed list during a network interruption.
                await asyncio.sleep(4)
                continue
            if self.enabled:
                for key, old in self.records.items():
                    if key not in updated:
                        send({"event": "device.removed", "params": old})
                for key, record in updated.items():
                    if key not in self.records:
                        send({"event": "device.added", "params": record})
                    elif self.records[key] != record:
                        send({"event": "device.removed", "params": self.records[key]})
                        send({"event": "device.added", "params": record})
            self.records = updated
            await asyncio.sleep(4)

    async def requests(self, reader, process):
        while line := await reader.readline():
            for message in messages(line):
                method = message.get("method")
                if method == "device.enable" and not self.enabled:
                    self.enabled = True
                    for record in self.records.values():
                        send({"event": "device.added", "params": record})
                elif method == "device.disable" and self.enabled:
                    for record in self.records.values():
                        send({"event": "device.removed", "params": record})
                    self.enabled = False
                elif method == "device.getDevices":
                    self.queries.add(message["id"])
            process.stdin.write(line)
            await process.stdin.drain()
        process.stdin.close()

    async def responses(self, process):
        while line := await process.stdout.readline():
            for message in messages(line):
                if message.get("id") in self.queries:
                    self.queries.remove(message["id"])
                    if isinstance(message.get("result"), list):
                        if self.android:
                            for record in message["result"]:
                                self.android.label(record)
                        message["result"].extend(self.records.values())
                elif self.android and message.get("event") in ("device.added", "device.removed"):
                    self.android.label(message.get("params") or {})
                send(message)

    async def run(self, args):
        reader = await stdin_reader()
        process = await asyncio.create_subprocess_exec(
            self.settings.flutter, *args, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, limit=2**22,
        )
        polls = []
        if (self.settings.project / "ios").is_dir():
            polls.append(asyncio.create_task(self.poll()))
        if self.android:
            polls.append(asyncio.create_task(self.android.poll()))
        input_task = asyncio.create_task(self.requests(reader, process))
        output_task = asyncio.create_task(self.responses(process))
        try:
            done, _ = await asyncio.wait((input_task, output_task),
                                         return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            if output_task in done:
                return await process.wait()
            return 0
        finally:
            for poll in polls:
                poll.cancel()
            input_task.cancel()
            output_task.cancel()
            await asyncio.gather(*polls, input_task, output_task, return_exceptions=True)
            if self.android:
                await self.android.close()
            if process.returncode is None:
                process.terminate()
                await process.wait()


SYNC_MANIFEST = r"""
import json, pathlib, sys
root = pathlib.Path(sys.argv[1]).resolve()
manifest = root / ".flutter-remote-sim-inputs.json"
current = set(json.load(sys.stdin))
previous_file = manifest
if not manifest.exists() and sys.argv[2]:
    previous_file = root / sys.argv[2]
previous = set(json.loads(previous_file.read_text())) if previous_file.exists() else set()
for name in previous - current:
    relative = pathlib.PurePosixPath(name)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Invalid source path")
    target = root / relative
    if target.parent.resolve().is_relative_to(root) and (target.is_file() or target.is_symlink()):
        target.unlink()
replacement = manifest.with_suffix(".tmp")
replacement.write_text(json.dumps(sorted(current)))
replacement.replace(manifest)
"""

RUN_ON_MINI = r"""
import os, sys
source, sdk, *args = sys.argv[1:]
os.chdir(source)
env = dict(os.environ)
env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
os.execve(sdk, [sdk, *args], env)
"""


class Workspace:
    def __init__(self, settings):
        self.settings = settings
        self.project = settings.project
        self.version = json.loads((self.project / ".fvmrc").read_text())["flutter"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", self.version):
            raise RuntimeError("Use an FVM version or revision without path separators.")

    async def prepare(self, create=True):
        home = Path(os.fsdecode(await self.settings.remote("/usr/bin/printenv", "HOME", timeout=12)).strip())
        if not home.is_absolute():
            raise RuntimeError("The remote SSH session did not provide a valid home path.")
        root = home / self.settings.remote_cache
        self.source = str(root / "source")
        self.staging = root / "app"
        remote_sdk = home / self.settings.remote_fvm / self.version
        self.remote_flutter = str(remote_sdk / "bin/flutter")
        local_version = json.loads((self.settings.sdk / "bin/cache/flutter.version.json").read_text())
        try:
            remote_version = json.loads(await self.settings.remote(
                "/bin/cat", str(remote_sdk / "bin/cache/flutter.version.json"),
                timeout=12,
            ))
        except RuntimeError as error:
            raise RuntimeError(f"Install Flutter {self.version} with FVM on the remote Mac.") from error
        local_revision = local_version.get("frameworkRevision")
        if not local_revision or local_revision != remote_version.get("frameworkRevision"):
            raise RuntimeError(
                f"The FVM SDKs for {self.version} use different Flutter revisions. "
                "Update the FVM pin or align both caches before starting debug."
            )
        if create:
            await self.settings.remote("/bin/mkdir", "-p", self.source, str(self.staging), timeout=12)

    async def sync(self):
        tracked, untracked = await asyncio.gather(
            capture(("/usr/bin/git", "-C", str(self.project), "ls-files", "-z",
                     "--recurse-submodules")),
            capture(("/usr/bin/git", "-C", str(self.project), "ls-files", "-z",
                     "--others", "--exclude-standard", "--", *self.settings.sync_roots)),
        )
        paths = []
        for entry in sorted(set((tracked + untracked).split(b"\0")) - {b""}):
            name = os.fsdecode(entry)
            target = self.project / name
            if not (target.is_file() or target.is_symlink()):
                continue
            if any(character in name for character in "\n\r"):
                raise RuntimeError("Source filename has a newline; rsync cannot synchronize it.")
            paths.append(name)
        await self.settings.transfer("--files-from=-", str(self.project) + "/",
                                     destination=shlex.quote(self.source + "/"),
                                     data=os.fsencode("\n".join(paths) + "\n"))
        await self.settings.remote("/usr/bin/python3", "-c", SYNC_MANIFEST, self.source,
                                   self.settings.legacy_manifest, data=json.dumps(paths).encode())

    def flutter_args(self, args):
        return ("/usr/bin/python3", "-c", RUN_ON_MINI, self.source, self.remote_flutter, *args)

    async def upload(self, app):
        with (app / "Info.plist").open("rb") as stream:
            info = plistlib.load(stream)
        if "iPhoneSimulator" not in info.get("CFBundleSupportedPlatforms", []):
            raise RuntimeError("Expected an iPhone Simulator .app.")
        if self.settings.bundle_id and info.get("CFBundleIdentifier") != self.settings.bundle_id:
            raise RuntimeError("The simulator bundle ID does not match the configured app.")
        # The last launch's bundle is an rsync basis for the next build.
        # This directory is separate from the simulator's installed app.
        self.bundle = str(self.staging / app.name)
        destination = shlex.quote(self.bundle + "/")
        await self.settings.remote("/bin/mkdir", "-p", self.bundle)
        await self.settings.transfer("--delete", str(app) + "/", destination=destination)


class Services:
    """Expose only this Flutter session's remote loopback services locally."""

    def __init__(self, settings, ssh_host=None):
        self.settings = settings
        self.ssh_host = ssh_host
        self.servers = {}
        self.connections = set()

    async def url(self, uri):
        remote = urlsplit(uri)
        if remote.hostname not in ("127.0.0.1", "localhost", "::1") or remote.port is None:
            raise RuntimeError("Flutter reported a service outside the remote loopback.")
        port = await self.open(remote.hostname, remote.port)
        return urlunsplit(remote._replace(netloc=f"127.0.0.1:{port}")), port

    async def open(self, host, port):
        key = (host, port)
        if key not in self.servers:
            async def client(reader, writer):
                task = asyncio.current_task()
                self.connections.add(task)
                try:
                    await self.forward(reader, writer, *key)
                finally:
                    self.connections.discard(task)

            self.servers[key] = await asyncio.start_server(client, "127.0.0.1", 0)
        return self.servers[key].sockets[0].getsockname()[1]

    async def forward(self, reader, writer, host, port):
        proc = None
        tasks = set()
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.settings.ssh("/usr/bin/nc", host, str(port), host=self.ssh_host),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            async def copy(source, sink):
                while payload := await source.read(65536):
                    sink.write(payload)
                    await sink.drain()

            tasks = {asyncio.create_task(copy(reader, proc.stdin)),
                     asyncio.create_task(copy(proc.stdout, writer))}
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            writer.close()
            if proc is not None and proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 3)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()

    async def close_connections(self):
        connections = list(self.connections)
        for task in connections:
            task.cancel()
        await asyncio.gather(*connections, return_exceptions=True)

    async def close(self):
        for server in self.servers.values():
            server.close()
        await asyncio.gather(*(server.wait_closed() for server in self.servers.values()))
        await self.close_connections()


ANDROID_EMULATORS = r"""
import json, os, pathlib, re, socket, subprocess, sys
sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
adb = pathlib.Path(sdk or pathlib.Path.home() / "Library/Android/sdk") / "platform-tools/adb"
if not os.access(adb, os.X_OK):
    sys.exit("Install Android SDK Platform-Tools on the remote Mac.")

def adb_servers():
    servers = {("127.0.0.1", 5037)}
    listeners = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-a", "-c", "adb", "-iTCP", "-sTCP:LISTEN", "-Fn"],
        capture_output=True, text=True, timeout=3,
    )
    for line in listeners.stdout.splitlines():
        match = re.fullmatch(r"n(127\.0\.0\.1|\[::1\]|\*):(\d+)", line)
        if match:
            host, port = match.groups()
            servers.add(("127.0.0.1" if host == "*" else host.strip("[]"), int(port)))
    return sorted(servers)

def device_lines(server):
    # Query the existing server without starting or replacing an ADB server.
    try:
        with socket.create_connection(server, timeout=1.5) as conn, conn.makefile("rb") as reader:
            conn.sendall(b"000ehost:devices-l")
            if reader.read(4) == b"OKAY":
                length = int(reader.read(4), 16)
                return reader.read(length).decode(errors="replace").splitlines()
    except (OSError, ValueError):
        pass
    return []

found = {}
for server in adb_servers():
    for line in device_lines(server):
        match = re.match(r"^emulator-(\d{4,5})\s+(device|offline)(?:\s|$)", line)
        if not match:
            continue
        port, state = int(match[1]), match[2]
        if not (5554 <= port < 65534 and port % 2 == 0):
            continue
        if port not in found or found[port][1] == "offline":
            model = re.search(r"\bmodel:(\S+)", line)
            name = model[1].replace("_", " ") if model else "Android Emulator"
            found[port] = (name, state)

devices = []
for port, (name, state) in found.items():
    if state == "device":
        try:
            result = subprocess.run([str(adb), "-s", f"emulator-{port}", "emu", "avd", "name"],
                                    capture_output=True, text=True, timeout=1)
            lines = result.stdout.splitlines()
            if result.returncode == 0 and lines and lines[-1] == "OK" and len(lines) > 1:
                name = lines[0]
        except subprocess.TimeoutExpired:
            pass
    devices.append((port + 1, name, state))
print(json.dumps(devices))
"""


def local_adb():
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    adb = Path(sdk or Path.home() / "Library/Android/sdk") / "platform-tools/adb"
    if not os.access(adb, os.X_OK):
        raise RuntimeError("Install Android SDK Platform-Tools on this Mac.")
    return str(adb)


def parse_adb_devices(output):
    records = {}
    for line in output.decode(errors="replace").splitlines():
        fields = line.split()
        if len(fields) >= 2 and not line.startswith(("List ", "*")):
            serial, state, *details = fields
            records[serial] = (state, dict(field.split(":", 1) for field in details if ":" in field))
    return records


async def android_emulators(settings, host=None):
    output = await settings.remote("/usr/bin/python3", "-c", ANDROID_EMULATORS, timeout=20, host=host)
    return {port: (name, state) for port, name, state in json.loads(output)}


class AndroidDiscovery:
    """Connect running emulators to the local ADB server over SSH."""

    def __init__(self, settings):
        self.settings = settings
        self.mappings = {}
        self.lock = None

    def acquire(self):
        if self.lock is not None:
            return True
        name = hashlib.sha256(self.settings.host.encode()).hexdigest()[:16]
        path = Path.home() / "Library/Caches/flutter-remote-sim" / f"android-{name}.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = path.open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            return False
        self.lock = lock
        return True

    async def poll(self):
        while True:
            try:
                if self.acquire():
                    await self.refresh()
            except (RuntimeError, OSError, ValueError, asyncio.TimeoutError):
                pass
            await asyncio.sleep(4)

    async def refresh(self):
        adb = local_adb()
        host = await self.settings.selected_host()
        visible = await android_emulators(self.settings, host)
        for port in self.mappings.keys() - visible.keys():
            await self.disconnect(port)
        attached = parse_adb_devices(await capture((adb, "devices"), timeout=8))
        for port, (name, state) in visible.items():
            if port not in self.mappings:
                if state != "device":
                    continue
                relay = Services(self.settings, host)
                local_port = await relay.open("127.0.0.1", port)
                self.mappings[port] = (f"127.0.0.1:{local_port}", relay, name)
            serial, relay, previous_name = self.mappings[port]
            if state == "device" and name != previous_name:
                self.mappings[port] = (serial, relay, name)
            switched = relay.ssh_host != host
            if switched:
                relay.ssh_host = host
                await relay.close_connections()
            if state == "device" and (switched or attached.get(serial, ("offline",))[0] == "offline"):
                if serial in attached:
                    await capture((adb, "disconnect", serial), timeout=8)
                await capture((adb, "connect", serial), timeout=8)

    def label(self, record):
        for serial, _relay, name in self.mappings.values():
            if record.get("id") == serial:
                record["name"] = f"{name} · {self.settings.label}"
                break

    async def disconnect(self, port):
        serial, relay, _name = self.mappings.pop(port)
        try:
            await capture((local_adb(), "disconnect", serial), timeout=5)
        except (RuntimeError, OSError, asyncio.TimeoutError):
            pass
        finally:
            await relay.close()

    async def close(self):
        try:
            await asyncio.gather(*(self.disconnect(port) for port in list(self.mappings)))
        finally:
            if self.lock is not None:
                self.lock.close()
                self.lock = None


class DebugRun:
    def __init__(self, settings, guid):
        self.settings = settings
        self.workspace = Workspace(settings)
        self.guid = guid
        self.services = Services(settings)
        self.log_reader = None
        self.log_task = None
        self.log_active = False

    async def start_logs(self, uri):
        helper = Path(__file__).with_name("vm_logs.dart")
        self.log_reader = await asyncio.create_subprocess_exec(
            str(self.settings.sdk / "bin/cache/dart-sdk/bin/dart"), str(helper),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=2**22,
        )
        self.log_reader.stdin.write((uri + "\n").encode())
        self.log_reader.stdin.close()
        try:
            ready = await asyncio.wait_for(self.log_reader.stdout.readline(), 6)
        except asyncio.TimeoutError:
            ready = b""
        if ready.strip() != b"ready":
            console("[Remote iOS] Dart logs unavailable. Showing simulator logs.", True)
            if self.log_reader.returncode is None:
                self.log_reader.terminate()
            return
        self.log_active = True
        self.log_task = asyncio.create_task(self.read_logs())

    async def read_logs(self):
        try:
            while line := await self.log_reader.stdout.readline():
                try:
                    entry = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                console(entry["text"], entry["error"])
        finally:
            self.log_active = False

    async def requests(self, reader, process):
        while line := await reader.readline():
            for message in messages(line):
                if message.get("method") == "app.restart":
                    try:
                        await self.workspace.sync()
                    except (RuntimeError, OSError, asyncio.TimeoutError) as error:
                        send({"id": message["id"], "error": f"Remote source sync failed: {error}"})
                        continue
                send(message, process.stdin)
                await process.stdin.drain()
        process.stdin.close()

    async def responses(self, process):
        while line := await process.stdout.readline():
            for message in messages(line):
                event = message.get("event")
                params = message.get("params") or {}
                if event == "app.start":
                    params["deviceId"] = DEVICE_PREFIX + self.guid
                    params["directory"] = str(self.workspace.project)
                elif event == "app.debugPort":
                    params["wsUri"], params["port"] = await self.services.url(params["wsUri"])
                    # The remote DevFS/source root cannot map local IDE breakpoints.
                    base = urlsplit(params.get("baseUri") or "")
                    if base.scheme == "file" and unquote(base.path).rstrip("/") == self.workspace.source:
                        params["baseUri"] = self.settings.project.as_uri() + "/"
                    await self.start_logs(params["wsUri"])
                elif event == "app.dtd":
                    params["uri"], _port = await self.services.url(params["uri"])
                elif event == "app.devTools":
                    # The IDE uses its local DevTools with the translated VM URI.
                    continue
                elif event == "app.log" and self.log_active and params.get("log", "").startswith("flutter: "):
                    continue
                send(message)
                if event == "app.started":
                    console("[Remote iOS] Ready for debug and hot reload.")

    async def local_build(self, args):
        build_args, run_args = project_args(self.settings, args)
        started = set(bundle_paths(self.settings))
        proc = await asyncio.create_subprocess_exec(
            self.settings.flutter, "build", "ios", "--simulator", "--debug",
            "--suppress-analytics", *build_args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, limit=2**22,
        )
        built = None
        try:
            while line := await proc.stdout.readline():
                message = line.decode(errors="replace").rstrip()
                if message:
                    console(message)
                match = re.search(r"Built (build/ios/iphonesimulator/.*\.app)", message)
                if match:
                    built = self.settings.project / match.group(1)
            if await proc.wait():
                raise RuntimeError("The local simulator build failed. See the output above.")
        finally:
            if proc.returncode is None:
                proc.terminate()
                await proc.wait()
        if self.settings.app:
            built = self.settings.project / "build/ios/iphonesimulator" / self.settings.app
        if built is None:
            candidates = bundle_paths(self.settings)
            created = set(candidates) - started
            if len(created) == 1:
                built = created.pop()
            elif len(candidates) == 1:
                built = candidates[0]
        if built is None or not built.is_dir():
            raise RuntimeError("Could not identify the built simulator .app. Configure --app explicitly.")
        return built, run_args

    async def run(self, args, existing=None):
        targets = await simulators(self.settings)
        if self.guid not in targets:
            raise RuntimeError("This simulator is no longer available on the remote Mac.")
        console(f"[Remote iOS] Preparing {targets[self.guid][0]} on {self.settings.label}.")
        if targets[self.guid][2] == "Shutdown":
            await self.settings.remote(*SIMCTL, "boot", self.guid, timeout=40)
        await self.settings.remote(*SIMCTL, "bootstatus", self.guid, "-b", timeout=180)
        await self.workspace.prepare()
        if existing is None:
            console("[Remote iOS] Building the simulator app.")
            existing, args = await self.local_build(args)
        else:
            _, args = project_args(self.settings, args)
        console("[Remote iOS] Syncing files over SSH.")
        await self.workspace.sync()
        await self.workspace.upload(existing)
        try:
            await self.settings.remote(*self.workspace.flutter_args(("pub", "get", "--offline", "--suppress-analytics")),
                                       timeout=120)
        except CommandError as error:
            if error.returncode == 255:
                raise
            console("[Remote iOS] Fetching remote dependencies.")
            await self.settings.remote(*self.workspace.flutter_args(("pub", "get", "--suppress-analytics")),
                                       timeout=300)
        forwarded = [*args, "--use-application-binary=" + self.workspace.bundle]
        host = await self.settings.selected_host()
        self.services.ssh_host = host
        console(f"[Remote iOS] Launching via {host}.")
        process = await asyncio.create_subprocess_exec(
            *self.settings.ssh(*self.workspace.flutter_args(forwarded), host=host),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, limit=2**22,
        )
        sender = asyncio.create_task(self.requests(await stdin_reader(), process))
        receiver = asyncio.create_task(self.responses(process))
        try:
            done, _pending = await asyncio.wait((sender, receiver), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            timeout = 10 if sender in done else None
            code = await asyncio.wait_for(process.wait(), timeout)
            if code == 255 and self.settings.fallback_host:
                console("[Remote iOS] SSH disconnected. Start Debug again to use the available link.", True)
            return code
        finally:
            sender.cancel()
            receiver.cancel()
            await asyncio.gather(sender, receiver, return_exceptions=True)
            if process.returncode is None:
                process.terminate()
                await process.wait()
            if self.log_reader is not None:
                if self.log_reader.returncode is None:
                    self.log_reader.terminate()
                await self.log_reader.wait()
            if self.log_task is not None:
                await self.log_task
            await self.services.close()


def argument_value(args, option):
    for index, value in enumerate(args):
        if value == option and index + 1 < len(args):
            return args[index + 1]
        if value.startswith(option + "="):
            return value.split("=", 1)[1]
    return None


def forwarded_run(args, guid):
    drop = {"-d", "--device-id", "--devtools-server-address"}
    output = []
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in drop:
            skip = True
        elif arg.split("=", 1)[0] not in drop:
            output.append(arg)
    return [*output, "--device-id=" + guid]


def project_args(settings, args):
    flavor = argument_value(args, "--flavor") or settings.flavor
    if settings.flavor and flavor != settings.flavor:
        raise RuntimeError(f"This installation is configured for flavor {settings.flavor}.")
    run = list(args)
    build = []
    if flavor:
        if argument_value(run, "--flavor") is None:
            run.append("--flavor=" + flavor)
        build.append("--flavor=" + flavor)
    target = argument_value(args, "--target") or argument_value(args, "-t")
    if not target:
        target = next((value for value in args if not value.startswith("-") and value.endswith(".dart")),
                      "lib/main.dart")
    target = Path(target)
    if target.is_absolute():
        target = target.relative_to(settings.project)
    if ".." in target.parts or not (settings.project / target).is_file():
        raise RuntimeError("The Flutter entry point must be inside the project.")
    build.append("--target=" + str(target))
    for index, value in enumerate(run):
        if value.startswith(("--dart-define=", "--dart-define-from-file=")):
            build.append(value)
        elif value in ("--dart-define", "--dart-define-from-file") and index + 1 < len(run):
            build.extend((value, run[index + 1]))
    existing_defines = {
        value.split("=", 1)[0]
        for index, arg in enumerate(run)
        for value in ([arg.split("=", 1)[1]] if arg.startswith("--dart-define=")
                      else run[index + 1:index + 2] if arg == "--dart-define" else [])
    }
    for define in settings.defines:
        if define.split("=", 1)[0] not in existing_defines:
            flag = "--dart-define=" + define
            build.append(flag)
            run.append(flag)
    return build, run


def bundle_paths(settings):
    return sorted((settings.project / "build/ios/iphonesimulator").glob("*.app"))


def create_sdk_overlay(settings, config, adapter=None):
    root = settings.overlay
    root.mkdir(parents=True, exist_ok=True)
    bin_dir = root / "bin"
    bin_dir.mkdir(exist_ok=True)
    for source, destination, override in (
        (settings.sdk, root, "bin"), (settings.sdk / "bin", bin_dir, "flutter")
    ):
        for entry in source.iterdir():
            if entry.name == override:
                continue
            target = destination / entry.name
            if target.is_symlink():
                if target.readlink() == entry:
                    continue
                target.unlink()
            if not target.exists():
                target.symlink_to(entry)
    executable = bin_dir / "flutter"
    launcher = executable.with_name(".flutter.tmp")
    launcher.write_text(
        "#!/bin/sh\nexec "
        + shlex.join(("/usr/bin/python3", str(adapter or Path(__file__).resolve()),
                      "--config", str(config)))
        + ' "$@"\n'
    )
    launcher.chmod(0o755)
    launcher.replace(executable)


def main(args):
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--config", type=Path, required=True)
    config_args, args = parser.parse_known_args(args)
    config = config_args.config.resolve()
    settings = Settings(json.loads(config.read_text()))
    if args[:1] == ["--prepare-ide-sdk"]:
        create_sdk_overlay(settings, config)
        return 0
    if args[:1] == ["--remote-devices"]:
        for guid, record in asyncio.run(simulators(settings)).items():
            print(guid, *record, sep="\t")
        return 0
    if args[:1] == ["daemon"]:
        return asyncio.run(Discovery(settings).run(args))
    target = argument_value(args, "--device-id") or argument_value(args, "-d") or ""
    if args[:1] != ["run"] or not target.startswith(DEVICE_PREFIX):
        os.execv(settings.flutter, [settings.flutter, *args])
    guid = target.removeprefix(DEVICE_PREFIX)
    if not UUID.fullmatch(guid) or "--machine" not in args:
        raise RuntimeError("Select the remote simulator in Android Studio.")
    if "--profile" in args or "--release" in args:
        raise RuntimeError("Use a Flutter debug-mode run configuration for the remote simulator.")
    if Path.cwd().resolve() != settings.project:
        raise RuntimeError("Open the configured Flutter project before using a remote simulator.")
    lock_path = settings.overlay / ".remote-session.lock"
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Stop the current remote iOS session before switching devices.")
        return asyncio.run(DebugRun(settings, guid).run(forwarded_run(args, guid)))


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (RuntimeError, OSError, ValueError, KeyError, asyncio.TimeoutError) as error:
        message = f"[Remote iOS] {error or 'The operation timed out.'}"
        if "--machine" in sys.argv and "run" in sys.argv:
            console(message, True)
        else:
            print(message, file=sys.stderr, flush=True)
        sys.exit(1)
