"""Offline tests: no portal credentials, network requests or actual MQTT broker."""
import contextlib
import io
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from bs4 import BeautifulSoup
from playwright.sync_api import TimeoutError as BrowserTimeout, Error as BrowserError
import main
from web_ui import page_html, export_csv


class DiagnosticsTests(unittest.TestCase):
    def test_timeout_stage_and_redaction(self):
        trace = main.SyncTrace({})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(main.StageError) as err:
                with trace.step('Invoice details'):
                    raise BrowserTimeout('secret-cookie secret-password example.test')
        self.assertEqual(err.exception.stage, 'Invoice details')
        self.assertEqual(err.exception.code, 'timeout')
        self.assertTrue(err.exception.retryable)
        self.assertNotIn('secret', out.getvalue())
        self.assertNotIn('example.test', main.safe_error(err.exception))
        self.assertIsNone(trace.diag['current_stage'])

    def test_nested_stage_keeps_inner_failure(self):
        trace = main.SyncTrace({})
        with self.assertRaises(main.StageError) as err:
            with trace.step('Invoice history'):
                with trace.step('Load page 2', verbose=True):
                    raise BrowserTimeout('private')
        self.assertEqual(err.exception.stage, 'Load page 2')

    def test_retry_bounded_and_reset(self):
        transient = main.PortalError('temporary', 'timeout', True)
        self.assertEqual(main.retry_schedule(43200, 0, transient), (300, 1))
        self.assertEqual(main.retry_schedule(43200, 1, transient), (900, 2))
        self.assertEqual(main.retry_schedule(43200, 2, transient), (43200, 0))
        self.assertEqual(main.retry_schedule(43200, 1, None), (43200, 0))
        for code in ('verification', 'authentication', 'access_denied', 'rate_limit', 'data_format'):
            self.assertEqual(main.retry_schedule(43200, 1, main.PortalError('safe', code)), (43200, 0))

    def test_response_classification(self):
        for status, headers, code, retry in [
            (503, {}, 'server', True), (403, {}, 'access_denied', False),
            (429, {}, 'rate_limit', False), (401, {}, 'access_denied', False),
            (403, {'cf-mitigated':'challenge'}, 'verification', False),
            (200, {'cf-mitigated':'challenge'}, 'verification', False),
        ]:
            with self.subTest(status=status, headers=headers):
                with self.assertRaises(main.PortalError) as err:
                    main.check_portal_response(SimpleNamespace(status=status, headers=headers))
                self.assertEqual((err.exception.code, err.exception.retryable), (code, retry))
        main.check_portal_response(SimpleNamespace(status=200, headers={}))
        self.assertEqual(main.classify_error(BrowserError('net::ERR_CONNECTION_RESET secret'))[0], 'network')

    def test_detect_challenge_and_debug(self):
        for markup, login in [('<title>Just a moment...</title>', False), ('<div class="g-recaptcha"></div>', True)]:
            with self.assertRaises(main.PortalError) as err:
                main.check_verification(BeautifulSoup(markup, 'html.parser'), login)
            self.assertEqual(err.exception.code, 'verification')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main.SyncTrace(debug=False).detail('hidden')
            main.SyncTrace(debug=True).detail('visible')
        self.assertNotIn('hidden', out.getvalue())
        self.assertIn('visible', out.getvalue())

    def test_diagnostics_without_snapshot(self):
        page = page_html(None, main.VERSION, diagnostics={'last_error':'Invoice details: timeout', 'failed_stage':'Invoice details', 'error_code':'timeout', 'retry_count':1}, tab='diagnostics').decode()
        for expected in ('Failed stage', 'Invoice details', 'Error code', 'timeout', 'Debug mode', 'Automatic retry'):
            self.assertIn(expected, page)

    def test_mqtt_count_unchanged(self):
        self.assertEqual(len(main.SENSORS) + len(main.STATISTICS) + len(main.BILL_SENSORS) + len(main.DIAGNOSTICS) + 2, 47)


class PortalReadTests(unittest.TestCase):
    def setUp(self):
        today = datetime.now(timezone.utc)
        date, period = today.strftime('%d.%m.%Y'), today.strftime('%m.%Y')
        self.options = {'username':'00000000', 'password':'test-only-secret', 'debug':True}
        self.pages = {
            '/account/login': '<input id="User"><input id="Password"><button name="b-entra">Login</button>',
            '/office/dashboard': '<h2>Datoria totală pe NLC</h2><ul><li>10 Lei</li></ul><h2>Avans</h2><ul><li>0 Lei</li></ul>',
            '/office/consumption': f'<table><thead><tr><th>Consum (kWh)</th></tr></thead><tbody><tr><td>{period}</td><td>10</td><td>20</td><td>10</td><td></td><td>Citit</td></tr></tbody></table>',
            '/office/bills': f'<div class="bills4last"><table><tbody><tr><td><a>{date}</a></td><td>Factura pt. energie el.</td><td>10</td><td>10</td><td>synthetic-reference</td><td>Achitata</td></tr></tbody></table></div>',
            'detail': f'<dl class="datos-salida"><dt>Data scadenței</dt><dd>{date}</dd><dt>Perioada de facturare</dt><dd>{date} - {date}</dd></dl>',
        }
        self.current = '/account/login'
        self.p = MagicMock()
        self.browser = self.p.chromium.launch.return_value
        self.page = self.browser.new_page.return_value
        self.page.goto.side_effect = self.goto
        self.page.content.side_effect = lambda: self.pages[self.current]
        self.page.locator.side_effect = self.locator
        self.patcher = patch.object(main, 'sync_playwright')
        self.patcher.start().return_value.start.return_value = self.p
        self.addCleanup(self.patcher.stop)
        self.trace = main.SyncTrace({}, debug=True)

    def goto(self, url, **kwargs):
        self.current = url.removeprefix(main.BASE)
        return SimpleNamespace(status=200, headers={})

    def locator(self, selector):
        loc = MagicMock()
        loc.count.return_value = int(selector == 'a[href="/account/logout"]')
        loc.is_visible.return_value = True
        if selector == '.bills4last tbody tr a':
            loc.first.click.side_effect = lambda **kw: setattr(self, 'current', 'detail')
        return loc

    def test_successful_initial_read_and_export(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            snapshot = main.read_data(self.options, trace=self.trace)
        self.assertTrue(main.valid_data(snapshot))
        self.assertEqual(len(snapshot['bill_history']),1)
        self.assertTrue(snapshot['bill_history_complete'])
        self.assertIn('Invoice details: wait for content',out.getvalue())
        self.assertNotIn('test-only-secret',out.getvalue())
        self.assertNotIn('synthetic-reference',out.getvalue())
        self.assertIn(b'billing_month', export_csv('consumption.csv',snapshot))
        self.browser.close.assert_called_once()
        self.p.stop.assert_called_once()

    def test_login_page_timeout(self):
        self.page.goto.side_effect = BrowserTimeout('private')
        with self.assertRaises(main.StageError) as err:
            main.read_data(self.options, trace=self.trace)
        self.assertEqual(err.exception.stage, 'Login page')
        self.browser.close.assert_called_once()
        self.p.stop.assert_called_once()

    def test_invoice_details_timeout_reports_exact_stage(self):
        original = self.locator
        def locator(selector):
            loc = original(selector)
            if selector == 'dl.datos-salida':
                loc.wait_for.side_effect = BrowserTimeout('private invoice detail')
            return loc
        self.page.locator.side_effect = locator
        with self.assertRaises(main.StageError) as err:
            main.read_data(self.options, trace=self.trace)
        self.assertEqual(err.exception.stage, 'Invoice details: wait for content')
        self.assertNotIn('private', main.safe_error(err.exception))

    def test_login_challenge_stops_before_filling_credentials(self):
        self.pages['/account/login'] += '<div class="g-recaptcha"></div>'
        with self.assertRaises(main.StageError) as err:
            main.read_data(self.options, trace=self.trace)
        self.assertEqual(err.exception.code, 'verification')
        self.assertFalse(err.exception.retryable)
        self.page.locator.assert_not_called()

    def test_browser_launch_failure_is_classified(self):
        self.p.chromium.launch.side_effect = BrowserTimeout('private launch detail')
        with self.assertRaises(main.StageError) as err:
            main.read_data(self.options, trace=self.trace)
        self.assertEqual(err.exception.stage, 'Browser startup')
        self.p.stop.assert_called_once()

    def test_optional_history_failure_keeps_cache(self):
        old = {'bill_history':[{'reference':'old'}], 'bill_history_complete':True}
        with patch.object(main,'collect_invoices',side_effect=BrowserTimeout('private')):
            snapshot = main.read_data(self.options, previous=old, trace=self.trace)
        self.assertTrue(main.valid_data(snapshot))
        self.assertEqual(snapshot['bill_history'],old['bill_history'])
        self.assertFalse(snapshot['bill_history_complete'])
        self.assertEqual(self.trace.history_error.stage,'Invoice history')
        self.assertTrue(self.trace.history_error.retryable)

    def test_access_denial_not_retried(self):
        self.page.goto.side_effect = lambda *a, **kw: SimpleNamespace(status=403, headers={})
        with self.assertRaises(main.StageError) as err:
            main.read_data(self.options, trace=self.trace)
        self.assertEqual(err.exception.code,'access_denied')
        self.assertFalse(err.exception.retryable)


if __name__ == '__main__':
    unittest.main()
