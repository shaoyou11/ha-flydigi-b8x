"""Short-lived BLE transactions, with physical status confirmation."""
import asyncio
import contextlib
import logging
from dataclasses import replace

from .protocol import (
    FIRMWARE_QUERY, NORMAL_MAX, NOTIFY, STATUS_QUERY, WRITE,
    effect_command, level_command, light_command, parse_firmware, parse_status,
)

_LOGGER = logging.getLogger(__name__)
FIRMWARE_TIMEOUT = 2
STATUS_TIMEOUT = 8


def _confirmed(before, after, packet):
    if packet[0] == 0x10:
        return after.light == bool(packet[1])
    if after.overclock or after.cold_protection != before.cold_protection:
        return False
    if packet[0] == 0x50:
        return (after.light and after.effect == packet[1]
                and before.mode_raw == after.mode_raw
                and bytes.fromhex(before.raw)[3:7] == bytes.fromhex(after.raw)[3:7])
    # Confirm all four grouped fields, including the raw wind bytes.
    return (after.mode_raw == packet[1]
            and bytes.fromhex(after.raw)[3:7] == packet[2:6])


async def exchange(client, command=None, *, firmware_version=None,
                   probe_firmware=False, allow_high_wind=False):
    """Only accept a matching notification received during the current request."""
    pending = None
    # Some B8X units announce their version before start_notify returns.
    # Keep only strict version frames from this connection, never early status.
    versions = set()

    def notified(sender, data):
        with contextlib.suppress(ValueError):
            versions.add(parse_firmware(data))
        if pending is None:
            return
        future, parse = pending
        if future.done():
            return
        try:
            result = parse(data)
        except ValueError:
            return
        if result is not None:
            future.set_result(result)

    async def request(packet, parse, timeout=STATUS_TIMEOUT):
        nonlocal pending
        future = asyncio.get_running_loop().create_future()
        pending = future, parse
        try:
            async with asyncio.timeout(timeout):
                await client.write_gatt_char(WRITE, packet, response=True)
                return await future
        finally:
            pending = None

    subscribed = False
    try:
        await client.start_notify(NOTIFY, notified)
        subscribed = True
        kind, expected = command if command is not None else (None, None)
        high_request = kind == 'wind' and type(expected) is int and expected > NORMAL_MAX
        experimental = kind == 'effect' or (allow_high_wind and (kind == 'cold' or high_request))
        if experimental and not versions:
            # Allow a notification queued just after subscription to arrive.
            await asyncio.sleep(0.15)
            if not versions:
                await request(FIRMWARE_QUERY, parse_firmware, FIRMWARE_TIMEOUT)

        status = await request(STATUS_QUERY, parse_status)
        if command is None and probe_firmware and not versions:
            try:
                await request(FIRMWARE_QUERY, parse_firmware, FIRMWARE_TIMEOUT)
            except Exception as err:
                _LOGGER.debug('Optional B8X firmware query failed: %r', err)
                firmware_version = None
        if len(versions) > 1:
            raise ValueError('Conflicting B8X firmware notifications')
        if versions:
            firmware_version = next(iter(versions))
        elif experimental:
            raise ValueError('No fresh B8X firmware confirmation')
        before = replace(status, firmware_version=firmware_version)
        if command is None:
            return before
        if kind == 'light':
            packet = light_command(expected)
        elif kind == 'effect':
            packet = effect_command(before, expected)
        else:
            packet = level_command(before, kind, expected, allow_high_wind=allow_high_wind)

        def confirmation(data):
            after = parse_status(data)
            if _confirmed(before, after, packet):
                return replace(after, firmware_version=firmware_version)
            return None

        return await request(packet, confirmation)
    finally:
        if subscribed:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.stop_notify(NOTIFY), 3)
