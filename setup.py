#!/usr/bin/python3
"""Install a project-local launcher for Flutter Remote Simulator."""

import argparse
import asyncio
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
import shutil
import sys
import tempfile

sys.dont_write_bytecode = True
from remote_flutter import Settings, Workspace, android_emulators, create_sdk_overlay, local_adb, simulators

INSTALLER = Path(__file__).resolve().parent
MANAGED = "flutter-remote-sim"


def installation(project):
    return project / ".fvm/remote-ios"


def installed_config(project):
    root = installation(project)
    config = root / "config.json"
    if root.is_symlink() or config.is_symlink() or not config.is_file():
        raise RuntimeError(f"No managed installation at {root}.")
    values = json.loads(config.read_text())
    if values.get("managed_by") != MANAGED or values.get("project") != str(project):
        raise RuntimeError(f"The existing directory at {root} belongs to another installation.")
    return config, values


@contextmanager
def update_lock(root):
    lock_file = root / "sdk/.remote-session.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with lock_file.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("Stop the remote Flutter debug session first.") from error
        yield


def write_config(config, values):
    with tempfile.NamedTemporaryFile(mode="w", dir=config.parent, delete=False) as stream:
        replacement = Path(stream.name)
    try:
        replacement.write_text(json.dumps(values, indent=2) + "\n")
        replacement.replace(config)
    finally:
        replacement.unlink(missing_ok=True)


def install(project, args):
    root = installation(project)
    configuration = root / "config.json"
    if not all((project / file).is_file() for file in ("pubspec.yaml", ".fvmrc")):
        raise RuntimeError("Use the root of an FVM-managed Flutter project.")
    if not (project / "ios").is_dir() and not (args.android and (project / "android").is_dir()):
        raise RuntimeError("Use an iOS project, or pass --android for an Android project.")
    if args.android:
        local_adb()
    if not (project / ".fvm/flutter_sdk/bin/flutter").is_file():
        raise RuntimeError("Run 'fvm install' and 'fvm use <version>' in the project first.")
    values = {
        "managed_by": MANAGED, "project": str(project), "overlay": str(root / "sdk"),
        "host": args.host, "fallback_host": args.fallback_host,
        "label": args.label, "devices": args.devices, "android": args.android,
        "flavor": args.flavor, "dart_defines": args.dart_define,
        "app": args.app, "bundle_id": args.bundle_id, "remote_fvm": args.remote_fvm,
    }
    settings = Settings(values)
    existing = root.exists() or root.is_symlink()
    if existing:
        _, previous = installed_config(project)
        for key in ("remote_cache", "legacy_manifest", "sync_roots"):
            if key in previous:
                values[key] = previous[key]
    updating = root if existing else Path(tempfile.mkdtemp(prefix=".remote-ios-", dir=root.parent))
    try:
        with update_lock(updating):
            adapter = root / "remote_flutter.py"
            for filename in (adapter.name, "vm_logs.dart"):
                replacement = updating / (filename + ".tmp")
                shutil.copyfile(INSTALLER / filename, replacement)
                replacement.replace(updating / filename)
            write_config(updating / configuration.name, values)
            settings.overlay = updating / "sdk"
            create_sdk_overlay(settings, configuration, adapter)
            if not existing:
                updating.rename(root)
    finally:
        if not existing and updating.exists():
            shutil.rmtree(updating)
    print(f"Set Android Studio's Flutter SDK path to {root / 'sdk'}")


async def doctor(project):
    _, values = installed_config(project)
    settings = Settings(values)
    print(f"Active SSH alias: {await settings.selected_host()}")
    if (project / "ios").is_dir():
        visible = await simulators(settings)
        workspace = Workspace(settings)
        await workspace.prepare(create=False)
        print(f"Flutter {workspace.version} matches on both Macs.")
        print(f"iOS simulators ({settings.device_scope}): {len(visible)}")
        for name, version, state in visible.values():
            print(f"  {name} · iOS {version} · {state}")
    if settings.android:
        local_adb()
        visible = await android_emulators(settings)
        print(f"Running Android emulators: {len(visible)}")
        for name, state in visible.values():
            print(f"  {name} · {state}")


def uninstall(project):
    installed_config(project)
    root = installation(project)
    with update_lock(root):
        shutil.rmtree(root)
    print(f"Restore Android Studio's Flutter SDK path to {project / '.fvm/flutter_sdk'}")


def main():
    if sys.platform != "darwin" or sys.version_info < (3, 9):
        raise RuntimeError("Use macOS with Python 3.9 or later on both Macs.")
    parser = argparse.ArgumentParser(description="Debug Flutter on simulators running on another Mac.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("install", "doctor", "uninstall"):
        command = commands.add_parser(name)
        command.add_argument("--project", required=True, type=Path)
        if name == "install":
            command.add_argument("--host", required=True, help="SSH config alias")
            command.add_argument("--fallback-host", help="Backup SSH alias for the same Mac and account")
            command.add_argument("--label", default="Remote Mac")
            command.add_argument("--devices", choices=("used", "booted", "all"), default="used",
                                 help="Which iOS simulators to show")
            command.add_argument("--android", action="store_true",
                                 help="Connect running remote Android emulators")
            command.add_argument("--remote-fvm", default="fvm/versions")
            command.add_argument("--flavor")
            command.add_argument("--dart-define", action="append", default=[])
            command.add_argument("--app", help="Override the built .app filename")
            command.add_argument("--bundle-id", help="Verify the built application's bundle ID")
    args = parser.parse_args()
    project = args.project.expanduser().resolve()
    if args.command == "install":
        install(project, args)
    elif args.command == "doctor":
        asyncio.run(doctor(project))
    else:
        uninstall(project)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, KeyError, asyncio.TimeoutError) as error:
        sys.exit(f"[Remote iOS] {error or 'The operation timed out.'}")
