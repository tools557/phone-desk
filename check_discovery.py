"""Read-only inventory check to run before restarting Phone Desk in native mode.

Prints counts only. Never opens a tunnel, starts capture or changes the server.
"""
import argparse
import asyncio
import inspect
import logging
import re
import sys

import aiohttp
from pymobiledevice3.remote.native_tunnel import browse_native_devices
from pymobiledevice3.usbmux import list_devices

from server.coredevice import native_identity
from server.devices import command

PHONES_URL = 'http://127.0.0.1:8766/api/phones'
SOURCES = {
    'physical': 'the macOS USB registry',
    'native': 'native device metadata',
    'usbmux': 'usbmux',
    'dashboard': 'the running Phone Desk',
}


def normalize(serial):
    return serial[:8] + '-' + serial[8:] if len(serial) == 24 and '-' not in serial else serial


async def physical_ids():
    # Match server.devices.discover without its version lookup or capture helper.
    report = await command('/usr/sbin/ioreg', '-r', '-c', 'IOUSBHostDevice', '-d', '1', '-l', '-w0')
    found = set()
    for device in report.decode(errors='replace').split('+-o ')[1:]:
        name = re.search(r'"USB Product Name" = "(iPhone|iPad|iPod[^"]*)"', device)
        serial = re.search(r'"USB Serial Number" = "([a-fA-F0-9-]+)"', device)
        if name and serial:
            found.add(normalize(serial[1]))
    return found


async def native_entries():
    return list(await browse_native_devices(timeout=1))


async def usbmux_ids():
    devices = list_devices()
    if inspect.isawaitable(devices):
        devices = await devices
    return {normalize(d.serial) for d in devices if d.connection_type == 'USB'}


async def dashboard_phones():
    """Return {id: (name, live)} for every non-demo phone."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as client:
        async with client.get(PHONES_URL, allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError('Unexpected dashboard status.')
            entries = (await response.json())['phones']
    phones = {}
    for entry in entries:
        if entry['demo'] is True:
            continue
        uid, name = entry['id'], entry['name']
        if not isinstance(uid, str) or not isinstance(name, str) or uid in phones:
            raise ValueError('Invalid dashboard inventory.')
        phones[uid] = name, entry['live'] is True
    return phones


async def read(source):
    """Return None on failure. Error details can contain device names or IDs."""
    try:
        async with asyncio.timeout(15):
            return await source()
    except Exception:
        return None


def verified_names(physical, entries):
    names = {}
    for uid in physical:
        try:
            identity = native_identity(entries, uid)
        except Exception:
            continue  # Malformed metadata cannot verify a phone.
        if identity:
            names[uid] = identity[0]
    return names


def evaluate(expected, physical, native, usbmux, dashboard):
    """Return (passed, printable lines). None marks an unreadable source."""
    values = dict(physical=physical, native=native, usbmux=usbmux, dashboard=dashboard)
    failed = [label for key, label in SOURCES.items() if values[key] is None]
    if failed:
        return False, [f'Could not read {label}.' for label in failed]

    names = verified_names(physical, native)
    live = {uid: name for uid, (name, fresh) in dashboard.items() if fresh}
    lines = [
        f'Expected: {expected}',
        f'Attached by USB: {len(physical)}',
        f'Verified by native metadata: {len(names)}',
        f'Live in Phone Desk: {len(live)} of {len(dashboard)} listed',
        f'Listed by usbmux over USB: {len(usbmux)}',
    ]
    missing = len(physical - usbmux)
    if not usbmux:
        lines.append('usbmux is empty. Native fallback required: use PHONE_DESK_TUNNEL=native.')
    elif missing:
        lines.append(f'usbmux omits {missing} attached. Native fallback required for them: '
                     'use PHONE_DESK_TUNNEL=native.')

    problems = []
    if len(physical) != expected:
        problems.append('The attached count differs from the expected count.')
    if set(names) != physical:
        problems.append(f'Attached but not verified: {len(physical - set(names))}.')
    if set(live) != physical:
        problems.append(f'Attached but not live: {len(physical - set(live))}. '
                        f'Live but not attached: {len(set(live) - physical)}.')
    stale = len(set(dashboard) - set(live) - physical)
    if stale:
        problems.append(f'Listed in Phone Desk but neither live nor attached: {stale}.')
    renamed = sum(names[uid] != live[uid] for uid in names.keys() & live.keys())
    if renamed:
        problems.append(f'Names that differ between Phone Desk and native metadata: {renamed}.')
    return not problems, lines + problems


async def check(expected):
    results = await asyncio.gather(*map(read, (
        physical_ids, native_entries, usbmux_ids, dashboard_phones)))
    return evaluate(expected, *results)


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('must be at least 1')
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description='Check phone discovery before a native mode restart. Read-only.')
    parser.add_argument('--expected', type=positive, required=True, metavar='COUNT',
                        help='number of phones that should be attached and live')
    args = parser.parse_args(argv)
    logging.disable(logging.CRITICAL)  # Library logs can contain device identifiers.
    try:
        passed, lines = asyncio.run(check(args.expected))
    except KeyboardInterrupt:
        print('Check cancelled.')
        return 130
    print('\n'.join(lines))
    print('PASS: attached, live and verified phones match.' if passed else
          'FAIL: do not restart yet. Resolve the items above and run this check again.')
    print('This is a snapshot of the inventory. It does not guarantee touch or video after a restart.')
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
