import asyncio
import importlib
import sys
import types
import unittest
from dataclasses import replace
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).parent
if ROOT.name == 'tests':
    ROOT = ROOT.parent
package = types.ModuleType('b8x_test')
package.__path__ = [str(ROOT / 'custom_components/flydigi_b8x')]
sys.modules['b8x_test'] = package
p = importlib.import_module('b8x_test.protocol')
session = importlib.import_module('b8x_test.session')
FRAME = bytes.fromhex('13000291280006050922378a2300ff0c030f006f')


class CodecTests(unittest.TestCase):
    def test_capture(self):
        status = p.parse_status(FRAME)
        self.assertEqual((status.cold_temperature, status.hot_temperature, status.rpm), (5.9, 34, 3500))
        self.assertEqual((status.wind_level, status.cold_level, status.light), (4000, 145, True))

    def test_truncated_or_wrong_frame(self):
        for frame in (FRAME[:-1], b'\x51' + FRAME[1:], FRAME + b'\x00'):
            with self.assertRaises(ValueError):
                p.parse_status(frame)

    def test_invalid_decimal(self):
        frame = bytearray(FRAME)
        frame[8] = 10
        with self.assertRaises(ValueError):
            p.parse_status(frame)

    def test_light_frames(self):
        self.assertEqual(p.light_command(False), b'\x10\x00')
        self.assertEqual(p.light_command(True), b'\x10\xff')
        with self.assertRaises(ValueError):
            p.light_command(1)

    def test_preserve_group(self):
        status = p.parse_status(FRAME)
        self.assertEqual(p.level_command(status, 'wind', 4100).hex(), '2000912900065c2800')
        self.assertEqual(p.level_command(status, 'cold', 144).hex(), '2000902800065c2800')

    def test_block_overclock_and_invalid_levels(self):
        for kind, value in [('wind', 5700), ('wind', 3900), ('wind', 4050),
                            ('cold', 230), ('cold', 0), ('cold', 144.5), ('other', 1)]:
            with self.assertRaises(ValueError):
                p.level_command(p.parse_status(FRAME), kind, value)

    def test_block_unverified_mode(self):
        frame = bytearray(FRAME)
        frame[2] = 0x42
        with self.assertRaises(ValueError):
            p.level_command(p.parse_status(frame), 'cold', 144)

    def test_mode_command_preserves_settings(self):
        self.assertEqual(p.level_command(p.parse_status(FRAME), 'mode', 1).hex(), '2001912800065c2800')
        with self.assertRaises(ValueError):
            p.level_command(p.parse_status(FRAME), 'mode', 2)

    def test_manual_level_keeps_mode(self):
        frame = bytearray(FRAME)
        frame[2] = 0x12
        self.assertEqual(p.level_command(p.parse_status(frame), 'cold', 144).hex(), '2001902800065c2800')


class FakeClient:
    def __init__(self, acknowledge=True):
        self.frame = bytearray(FRAME)
        self.callback = None
        self.writes = []
        self.stopped = False
        self.acknowledge = acknowledge

    async def start_notify(self, uuid, callback):
        self.callback = callback

    async def stop_notify(self, uuid):
        self.stopped = True

    async def write_gatt_char(self, uuid, data, response):
        self.writes.append(bytes(data))
        if data == b'\x13':
            self.callback(None, self.frame)
        elif self.acknowledge:
            if data[0] == 0x10:
                self.frame[14] = data[1]
            else:
                self.frame[2] = (data[1] << 4) | (self.frame[2] & 15)
                self.frame[3] = data[2]
                self.frame[4:6] = data[3:5]
            self.callback(None, self.frame)


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_read(self):
        client = FakeClient()
        status = await session.exchange(client)
        self.assertEqual(status.rpm, 3500)
        self.assertEqual(client.writes, [b'\x13'])
        self.assertTrue(client.stopped)

    async def test_light_confirmed(self):
        client = FakeClient()
        status = await session.exchange(client, ('light', False))
        self.assertFalse(status.light)
        self.assertTrue(client.stopped)

    async def test_group_confirmed_from_fresh_snapshot(self):
        client = FakeClient()
        client.frame[6] = 12
        status = await session.exchange(client, ('wind', 4100))
        self.assertEqual(status.wind_level, 4100)
        self.assertEqual(client.writes[-1].hex(), '20009129000c5c2800')
        self.assertTrue(client.stopped)

    async def test_cold(self):
        status = await session.exchange(FakeClient(), ('cold', 144))
        self.assertEqual(status.cold_level, 144)

    async def test_mode(self):
        status = await session.exchange(FakeClient(), ('mode', 1))
        self.assertEqual(status.mode_raw, 1)
        self.assertEqual(status.cold_level, 145)
        self.assertEqual(status.wind_level, 4000)

    async def test_unconfirmed_not_optimistic(self):
        client = FakeClient(acknowledge=False)
        task = asyncio.create_task(session.exchange(client, ('cold', 144)))
        await asyncio.sleep(0.01)
        self.assertFalse(task.done())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(client.stopped)

    async def test_rejected_command_still_releases_notify(self):
        client = FakeClient()
        with self.assertRaises(ValueError):
            await session.exchange(client, ('cold', 230))
        self.assertTrue(client.stopped)


# Issue #1, Android 7.2.11.2 / B8X 0.5.5. Setpoint and measured RPM differ.
MANUAL = bytes.fromhex('130012af370006f40820afe83700ff1000020000')
ACTIVE = bytes.fromhex('130012af370006f30120b8f93c00ff1000820000')
STOPPED = bytes.fromhex('130012af370006f30120aff73b28ff1000020000')
VERSION = b'0.5.5\0'


def captured(frame=MANUAL):
    return replace(p.parse_status(frame), firmware_version='0.5.5')


class CaptureTests(unittest.TestCase):
    def test_temperature_and_independent_flags(self):
        for frame, temp, rpm, oc in [(MANUAL, -12.8, 5500, False),
                                     (ACTIVE, -13.1, 6000, True),
                                     (STOPPED, -13.1, 5940, False)]:
            status = p.parse_status(frame)
            self.assertEqual((status.cold_temperature, status.wind_level, status.rpm),
                             (temp, 5500, rpm))
            self.assertEqual(status.overclock, oc)
            self.assertFalse(status.cold_protection)
        self.assertTrue(p.parse_status(FRAME).cold_protection)

    def test_version_is_bounded_and_terminated(self):
        for frame in (VERSION, VERSION.ljust(20, b'\0')):
            self.assertEqual(p.parse_firmware(frame), '0.5.5')
        for frame in (FRAME, b'', b'0.5.5', b'0.5\0abc', b'a.1\0', b'\xff.5\0',
                      b'0..5\0', b'0.\0', b'1\0', b'1.' + b'9' * 15 + b'\0', VERSION + bytes(15)):
            with self.subTest(frame=frame), self.assertRaises(ValueError):
                p.parse_firmware(frame)

    def test_extended_range_requires_all_conditions(self):
        for speed in range(4600, 5501, 100):
            packet = p.level_command(captured(), 'wind', speed, allow_high_wind=True)
            self.assertEqual(packet, bytes((0x20, 1, 175, speed // 100, 0, 6, 92, 40, 0)))
        for speed in (4501, 5550, 5600, 5700, 6000, 5500.0, True):
            with self.assertRaises(ValueError):
                p.level_command(captured(), 'wind', speed, allow_high_wind=True)
        for status, enabled in [(captured(), False), (captured(FRAME), True),
                                (captured(ACTIVE), True), (p.parse_status(MANUAL), True),
                                (replace(captured(), firmware_version='0.5.6'), True)]:
            with self.assertRaises(ValueError):
                p.level_command(status, 'wind', 5500, allow_high_wind=enabled)

    def test_group_replay_and_recovery(self):
        high = captured()
        with self.assertRaises(ValueError):
            p.level_command(high, 'mode', 0, allow_high_wind=True)
        with self.assertRaises(ValueError):
            p.level_command(high, 'cold', 145)
        self.assertEqual(p.level_command(high, 'cold', 145, allow_high_wind=True).hex(),
                         '2001913700065c2800')
        self.assertEqual(p.level_command(high, 'wind', 4500).hex(), '2001af2d00065c2800')
        for index, value, kind, requested in [(3, 184, 'wind', 4500), (4, 57, 'cold', 145),
                                              (5, 100, 'cold', 145), (17, 0x82, 'wind', 4500)]:
            frame = bytearray(MANUAL)
            frame[index] = value
            with self.assertRaises(ValueError):
                p.level_command(captured(frame), kind, requested, allow_high_wind=True)

    def test_effect_allowlist_and_checksum(self):
        self.assertEqual(set(p.EFFECTS.values()), {3, 4, 5, 6, 11, 12, 16, 17})
        for code in p.EFFECTS.values():
            packet = p.effect_command(captured(), code)
            self.assertEqual(packet, bytes((0x50, code)) + bytes(17) + bytes((0x50 + code,)))
        for code in (0, 0x12, 255, 3.0):
            with self.assertRaises(ValueError):
                p.effect_command(captured(), code)
        for status in (captured(ACTIVE), p.parse_status(MANUAL),
                       replace(captured(), light=False), replace(captured(), mode_raw=3),
                       replace(captured(), effect=0x12)):
            with self.assertRaises(ValueError):
                p.effect_command(status, 3)


class ScriptedClient:
    """Emit notifications during writes, including interleaved or stale packets."""

    def __init__(self, *responses):
        self.responses = iter(responses)
        self.writes = []
        self.stopped = False

    async def start_notify(self, uuid, callback):
        self.notify = callback
        self.notify(None, ACTIVE)  # Must not become the initial snapshot.

    async def write_gatt_char(self, uuid, data, response):
        self.writes.append(data)
        for frame in next(self.responses):
            if isinstance(frame, Exception):
                raise frame
            self.notify(None, frame)

    async def stop_notify(self, uuid):
        self.stopped = True


class ExtendedSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_subscription_announcement(self):
        class Announce(ScriptedClient):
            async def start_notify(self, uuid, callback):
                await super().start_notify(uuid, callback)
                callback(None, VERSION)
        client = Announce([FRAME])
        result = await session.exchange(client, probe_firmware=True)
        self.assertEqual(result.firmware_version, '0.5.5')
        self.assertEqual(client.writes, [p.STATUS_QUERY])
        client = Announce([MANUAL], [STOPPED])
        await session.exchange(client, ('wind', 5500), allow_high_wind=True)
        self.assertEqual(client.writes[0], p.STATUS_QUERY)
        client = Announce([b'0.5.6\0', MANUAL])
        with self.assertRaises(ValueError):
            await session.exchange(client, ('wind', 5500), allow_high_wind=True)
        self.assertEqual(client.writes, [p.STATUS_QUERY])

    async def test_version_during_status(self):
        client = ScriptedClient([VERSION, FRAME])
        result = await session.exchange(client, probe_firmware=True)
        self.assertEqual(result.firmware_version, '0.5.5')

    async def test_optional_firmware_interleaving_and_cache(self):
        client = ScriptedClient([FRAME], [MANUAL, b'0..5\0', VERSION])
        status = await session.exchange(client, probe_firmware=True)
        self.assertEqual(client.writes, [b'\x13', b'\x52\x00'])
        self.assertEqual((status.mode_raw, status.firmware_version), (0, '0.5.5'))
        self.assertTrue(client.stopped)
        client = ScriptedClient([FRAME])
        status = await session.exchange(client, firmware_version=status.firmware_version)
        self.assertEqual(client.writes, [b'\x13'])
        self.assertEqual(status.firmware_version, '0.5.5')

    async def test_unsupported_firmware_preserves_status(self):
        for response in ([], [b'0.5.5'], [RuntimeError('GATT error')]):
            client = ScriptedClient([FRAME], response)
            with patch.object(session, 'FIRMWARE_TIMEOUT', 0.01):
                status = await session.exchange(client, probe_firmware=True)
            self.assertIsNone(status.firmware_version)
            self.assertEqual(status.rpm, 3500)
            self.assertTrue(client.stopped)

    async def test_high_wind_fresh_snapshot_and_confirmed_setpoint(self):
        low = bytearray(MANUAL)
        low[4] = 45
        client = ScriptedClient([FRAME, VERSION], [low], [VERSION, low, STOPPED])
        status = await session.exchange(client, ('wind', 5500), allow_high_wind=True)
        self.assertEqual(status.rpm, 5940)
        self.assertEqual(client.writes, [b'\x52\0', b'\x13', bytes.fromhex('2001af3700065c2800')])
        self.assertTrue(client.stopped)

    async def test_reject_stale_permissions_and_unsafe_modes(self):
        for version, snapshot in [(b'0.5.6\0', MANUAL), (VERSION, ACTIVE), (VERSION, FRAME)]:
            client = ScriptedClient([version], [snapshot])
            with self.assertRaises(ValueError):
                await session.exchange(client, ('wind', 5500), firmware_version='0.5.5',
                                       allow_high_wind=True)
            self.assertEqual(client.writes, [b'\x52\0', b'\x13'])
            self.assertTrue(client.stopped)
        client = ScriptedClient([MANUAL])
        with self.assertRaises(ValueError):
            await session.exchange(client, ('wind', 5500), firmware_version='0.5.5')
        self.assertEqual(client.writes, [b'\x13'])

    async def test_no_confirmation_from_stale_or_changed_group(self):
        for index in (2, 3, 4, 5, 6, 17):
            changed = bytearray(MANUAL)
            changed[index] ^= 0x10 if index == 2 else 1
            client = ScriptedClient([VERSION], [MANUAL, MANUAL], [ACTIVE, changed])
            with patch.object(session, 'STATUS_TIMEOUT', 0.01), self.assertRaises(TimeoutError):
                await session.exchange(client, ('wind', 5500), allow_high_wind=True)
            self.assertTrue(client.stopped)

    async def test_effect_requires_status_confirmation(self):
        breathing = bytearray(MANUAL)
        breathing[15] = 5
        client = ScriptedClient([VERSION], [MANUAL], [MANUAL, breathing])
        status = await session.exchange(client, ('effect', 5))
        self.assertEqual(status.effect_name, '呼吸')
        self.assertEqual(client.writes[-1].hex(), '5005000000000000000000000000000000000055')
        client = ScriptedClient([VERSION], [MANUAL], [MANUAL, b'\x51' + bytes(19)])
        with patch.object(session, 'STATUS_TIMEOUT', 0.01), self.assertRaises(TimeoutError):
            await session.exchange(client, ('effect', 5))
        self.assertTrue(client.stopped)

    async def test_firmware_timeout_fails_closed_on_write(self):
        client = ScriptedClient([FRAME])
        with patch.object(session, 'FIRMWARE_TIMEOUT', 0.01), self.assertRaises(TimeoutError):
            await session.exchange(client, ('wind', 5500), firmware_version='0.5.5',
                                   allow_high_wind=True)
        self.assertEqual(client.writes, [b'\x52\0'])
        self.assertTrue(client.stopped)


if __name__ == '__main__':
    unittest.main()
