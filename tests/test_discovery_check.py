import contextlib
import io
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer

import check_discovery as check

A = '00000000-000000000000000A'
B = '00000000-000000000000000B'
NAMES = {A: 'Synthetic One', B: 'Synthetic Two'}


def registry(*ids, product='iPhone'):
    return ''.join(f'+-o {product}@1\n  "USB Product Name" = "{product}"\n'
                   f'  "USB Serial Number" = "{uid.replace("-", "")}"\n' for uid in ids).encode()


def native(uid, name=None, **changes):
    return {'udid': uid, 'virtual': False, 'authState': {'rawCase': 'authenticated'},
            'deviceKVSData': {'NULL': {'UniqueDeviceID': uid, 'ProductVersion': '27.0',
                                       'DeviceName': name or NAMES[uid]}}, **changes}


def listed(*ids, live=True):
    return {uid: (NAMES[uid], live) for uid in ids}


class EvaluateTests(unittest.TestCase):
    def setUp(self):
        parser = patch('server.coredevice.parse_device_kvs_data', side_effect=lambda raw: raw)
        parser.start()
        self.addCleanup(parser.stop)

    def evaluate(self, **changes):
        values = dict(expected=2, physical={A, B}, native=[native(A), native(B)],
                      usbmux={A, B}, dashboard=listed(A, B))
        passed, lines = check.evaluate(**{**values, **changes})
        output = '\n'.join(lines)
        for private in (A, B, *NAMES.values(), 'Renamed'):
            self.assertNotIn(private, output)
        return passed, output

    def test_exact_match_passes(self):
        passed, output = self.evaluate()
        self.assertTrue(passed)
        self.assertNotIn('fallback', output)

    def test_usbmux_gaps_require_native_fallback(self):
        for usbmux, text in ((set(), 'usbmux is empty'), ({A}, 'usbmux omits 1')):
            with self.subTest(text):
                passed, output = self.evaluate(usbmux=usbmux)
                self.assertTrue(passed)
                self.assertIn(text, output)
                self.assertIn('Native fallback required', output)

    def test_mismatches_fail(self):
        cases = {
            'expected count': dict(expected=1),
            'nothing attached': dict(physical=set(), dashboard={}),
            'swapped device': dict(expected=1, physical={A}, dashboard=listed(B)),
            'missing from dashboard': dict(dashboard=listed(A)),
            'not live': dict(dashboard=listed(A) | listed(B, live=False)),
            'stale listing': dict(expected=1, physical={A},
                                  dashboard=listed(A) | listed(B, live=False)),
            'not native': dict(native=[native(A)]),
            'duplicate native': dict(native=[native(A), native(B), native(B)]),
            'unauthenticated': dict(native=[native(A), native(B, authState={'rawCase': 'no'})]),
            'malformed native': dict(native=[native(A), native(B, authState=None)]),
            'renamed': dict(native=[native(A), native(B, 'Renamed')]),
        }
        for label, changes in cases.items():
            with self.subTest(label):
                self.assertFalse(self.evaluate(**changes)[0])

    def test_unreadable_source_fails(self):
        for source in check.SOURCES:
            with self.subTest(source):
                passed, output = self.evaluate(**{source: None})
                self.assertFalse(passed)
                self.assertIn('Could not read', output)


class SourceTests(unittest.IsolatedAsyncioTestCase):
    async def serve(self, handler):
        async def other(_):
            return web.json_response({'phones': []})
        app = web.Application()
        app.router.add_get('/api/phones', handler)
        app.router.add_get('/other', other)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        url = patch.object(check, 'PHONES_URL', str(server.make_url('/api/phones')))
        url.start()
        self.addCleanup(url.stop)

    async def test_registry_ids_are_normalized_and_filtered(self):
        report = registry(A) + registry(B, product='Keyboard')
        with patch.object(check, 'command', new_callable=AsyncMock, return_value=report) as command:
            self.assertEqual(await check.physical_ids(), {A})
        self.assertEqual(command.await_args.args[0], '/usr/sbin/ioreg')

    async def test_usbmux_ignores_network_devices(self):
        devices = [SimpleNamespace(serial=A.replace('-', ''), connection_type='USB'),
                   SimpleNamespace(serial=B, connection_type='Network')]
        with patch.object(check, 'list_devices', new_callable=AsyncMock, return_value=devices):
            self.assertEqual(await check.usbmux_ids(), {A})

    async def test_dashboard_excludes_demo(self):
        async def phones(_):
            return web.json_response({'phones': [
                dict(id='sandbox', name='Demo', demo=True, live=True),
                dict(id=A, name=NAMES[A], demo=False, live=True),
                dict(id=B, name=NAMES[B], demo=False, live=False)]})
        await self.serve(phones)
        self.assertEqual(await check.dashboard_phones(), listed(A) | listed(B, live=False))

    async def test_dashboard_redirect_is_rejected(self):
        async def redirect(_):
            raise web.HTTPFound('/other')
        await self.serve(redirect)
        self.assertIsNone(await check.read(check.dashboard_phones))


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(logging.disable, logging.root.manager.disable)

    def run_main(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = check.main(args)
        return code, output.getvalue()

    def test_errors_are_not_printed(self):
        failure = ValueError(f'{NAMES[A]} {A}')
        with patch.object(check, 'command', side_effect=failure), \
             patch.object(check, 'browse_native_devices', side_effect=failure), \
             patch.object(check, 'list_devices', side_effect=failure), \
             patch.object(check.aiohttp, 'ClientSession', side_effect=failure):
            code, output = self.run_main('--expected', '1')
        self.assertEqual(code, 1)
        self.assertIn('FAIL', output)
        self.assertIn('does not guarantee touch or video', output)
        self.assertNotIn(A, output)
        self.assertNotIn(NAMES[A], output)

    def test_pass_exit_code_and_disclaimer(self):
        with patch.object(check, 'check', new_callable=AsyncMock, return_value=(True, [])):
            code, output = self.run_main('--expected', '2')
        self.assertEqual(code, 0)
        self.assertIn('PASS', output)
        self.assertIn('does not guarantee touch or video', output)

    def test_expected_must_be_positive(self):
        for args in ((), ('--expected', '0'), ('--expected', '-1'), ('--expected', 'x')):
            with self.subTest(args), self.assertRaises(SystemExit) as caught:
                self.run_main(*args)
            self.assertEqual(caught.exception.code, 2)


if __name__ == '__main__':
    unittest.main()
