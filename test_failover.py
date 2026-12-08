import tempfile
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

import remote_flutter as bridge


class FailoverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        project = Path(directory.name)
        self.settings = bridge.Settings({
            "project": str(project),
            "overlay": str(project / "sdk"),
            "host": "mini-wired",
            "fallback_host": "mini-wifi",
        })

    async def test_prefers_primary_again_after_it_returns(self):
        probe = AsyncMock(side_effect=[
            bridge.CommandError(255, "connection refused"), b"", b"",
        ])
        with patch.object(bridge, "capture", probe):
            self.assertEqual(await self.settings.selected_host(), "mini-wifi")
            self.assertEqual(await self.settings.selected_host(), "mini-wifi")
            self.assertEqual(await self.settings.selected_host(refresh=True), "mini-wired")
        self.assertEqual([call.args[0][-2] for call in probe.await_args_list],
                         ["mini-wired", "mini-wifi", "mini-wired"])

    async def test_retries_rsync_over_new_link_after_transport_error(self):
        run = AsyncMock(side_effect=[
            b"", bridge.CommandError(255, "link disconnected"),
            bridge.CommandError(255, "link unavailable"), b"", b"",
        ])
        with patch.object(bridge, "capture", run):
            await self.settings.transfer("source", destination="/tmp/destination")
        commands = [call.args[0][-1] for call in run.await_args_list if call.args[0][0] == bridge.RSYNC[0]]
        self.assertEqual(commands, ["mini-wired:/tmp/destination", "mini-wifi:/tmp/destination"])

    async def test_android_reconnects_with_same_serial_on_route_change(self):
        android = bridge.AndroidDiscovery(self.settings)
        relay = bridge.Services(self.settings, "mini-wired")
        serial = "127.0.0.1:61005"
        android.mappings[5555] = (serial, relay, "Emulator")
        run = AsyncMock(return_value=f"List of devices attached\n{serial}\tdevice\n".encode())
        with patch.object(self.settings, "selected_host", AsyncMock(return_value="mini-wifi")), \
             patch.object(bridge, "android_emulators", AsyncMock(return_value={5555: ("Emulator", "device")})), \
             patch.object(bridge, "local_adb", return_value="adb"), \
             patch.object(relay, "close_connections", AsyncMock()) as close, \
             patch.object(bridge, "capture", run):
            await android.refresh()
        self.assertEqual(android.mappings[5555][0], serial)
        self.assertEqual(relay.ssh_host, "mini-wifi")
        close.assert_awaited_once()
        self.assertEqual([call.args[0] for call in run.await_args_list],
                         [("adb", "devices"), ("adb", "disconnect", serial), ("adb", "connect", serial)])
