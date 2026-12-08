from contextlib import redirect_stdout
import io
import json
import subprocess
import unittest
from unittest.mock import MagicMock, patch

from remote_flutter import ANDROID_EMULATORS


class AndroidDiscoveryTests(unittest.TestCase):
    def test_reads_existing_servers_and_prefers_an_online_emulator(self):
        listings = {
            ("127.0.0.1", 5037): b"emulator-5554\toffline\n",
            ("127.0.0.1", 5038): b"emulator-5554\tdevice model:test_fold\nusb-phone\tdevice\n",
        }
        queried = []

        def connect(address, timeout):
            queried.append(address)
            response = listings[address]
            connection = MagicMock()
            connection.__enter__.return_value = connection
            connection.makefile.return_value = io.BytesIO(b"OKAY%04x" % len(response) + response)
            return connection

        def run(command, **kwargs):
            if command[0] == "/usr/sbin/lsof":
                return subprocess.CompletedProcess(command, 0, stdout="n127.0.0.1:5038\nn192.0.2.4:5039\n")
            self.assertEqual(command[1:], ["-s", "emulator-5554", "emu", "avd", "name"])
            return subprocess.CompletedProcess(command, 0, stdout="Fold_API\nOK\n")

        with patch("os.access", return_value=True), patch("socket.create_connection", side_effect=connect), \
             patch("subprocess.run", side_effect=run), redirect_stdout(io.StringIO()) as output:
            exec(ANDROID_EMULATORS, {})

        self.assertEqual(queried, [("127.0.0.1", 5037), ("127.0.0.1", 5038)])
        self.assertEqual(json.loads(output.getvalue()), [[5555, "Fold_API", "device"]])
