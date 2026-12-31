import json
import os
import math
import re
import time
import signal
import threading
import hashlib
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as BrowserTimeout, Error as BrowserError
import paho.mqtt.client as mqtt
from web_ui import start_web

BASE = 'https://oficiulonline.premierenergy.md'
VERSION = '0.1.1'
MIN_ATTEMPT_INTERVAL = 60
RETRY_DELAYS = (300, 900)


class PortalError(RuntimeError):
    def __init__(self, message, code='portal_data', retryable=False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class StageError(PortalError):
    def __init__(self, stage, message, code, retryable):
        super().__init__(message, code, retryable)
        self.stage = stage


def classify_error(error):
    # Never include raw exceptions, URLs, selectors containing personal data,
    # network addresses, credentials, HTML, or page screenshots in diagnostics.
    if isinstance(error, PortalError):
        return error.code, str(error), error.retryable
    if isinstance(error, BrowserTimeout):
        return 'timeout', 'Portal or browser timeout', True
    if isinstance(error, BrowserError):
        if any(marker in str(error) for marker in (
            'ERR_CONNECTION_TIMED_OUT', 'ERR_CONNECTION_RESET',
            'ERR_CONNECTION_CLOSED', 'ERR_CONNECTION_REFUSED',
            'ERR_NAME_NOT_RESOLVED', 'ERR_NETWORK_CHANGED',
            'ERR_INTERNET_DISCONNECTED', 'ERR_TIMED_OUT',
        )):
            return 'network', 'Temporary portal network failure', True
        return 'browser', 'Browser operation failed', False
    if isinstance(error, (ValueError, KeyError, IndexError, StopIteration, AttributeError, TypeError)):
        return 'data_format', 'Unexpected portal data format', False
    return 'unexpected', 'Portal or browser operation failed', False


class SyncTrace:
    def __init__(self, diagnostics=None, debug=False):
        self.diag = diagnostics if diagnostics is not None else {}
        self.debug = debug
        self.history_error = None

    @contextmanager
    def step(self, stage, verbose=False):
        started = time.monotonic()
        previous = self.diag.get('current_stage')
        self.diag['current_stage'] = stage
        if not verbose or self.debug:
            log(f'Stage started: {stage}.')
        try:
            yield
        except StageError:
            raise
        except Exception as error:
            code, message, retryable = classify_error(error)
            log(f'Stage failed: {stage}; {code}; {message}; {time.monotonic()-started:.2f} s.')
            raise StageError(stage, message, code, retryable) from None
        else:
            if not verbose or self.debug:
                log(f'Stage completed: {stage}; {time.monotonic()-started:.2f} s.')
        finally:
            self.diag['current_stage'] = previous

    def detail(self, message):
        if self.debug:
            log('Debug: ' + message)


def retry_schedule(interval, retries, error):
    # Only bounded retries for transient failures; never retry access denial,
    # verification challenges, authentication failures or invalid data early.
    if error is not None and error.retryable and retries < len(RETRY_DELAYS):
        return min(interval, RETRY_DELAYS[retries]), retries + 1
    return interval, 0


def check_portal_response(response):
    if not response:
        raise PortalError('Portal returned no response', 'network', True)
    if response.headers.get('cf-mitigated', '').lower() == 'challenge':
        raise PortalError('Portal verification required (Cloudflare)', 'verification')
    if response.status == 429:
        raise PortalError('Portal rate limit; waiting for regular interval', 'rate_limit')
    if response.status in (401, 403):
        raise PortalError(f'Portal access denied (HTTP {response.status})', 'access_denied')
    if 500 <= response.status <= 599:
        raise PortalError(f'Portal server error (HTTP {response.status})', 'server', True)
    if response.status != 200:
        raise PortalError(f'Unexpected portal HTTP status {response.status}', 'http')


def check_verification(soup, login=False):
    title = soup.title.get_text(strip=True).casefold() if soup.title else ''
    if soup.select_one('#challenge-form, #challenge-spinner, #cf-challenge-running') or title in ('just a moment...', 'attention required! | cloudflare'):
        raise PortalError('Portal verification required (Cloudflare)', 'verification')
    if login and soup.select_one('.g-recaptcha, iframe[src*="recaptcha/api2/anchor"], .cf-turnstile, iframe[src*="challenges.cloudflare.com"]'):
        raise PortalError('Manual verification required (CAPTCHA)', 'verification')

def number(s):
    return float(s.replace('Lei', '').replace(' ', '').replace(',', '.'))


BILL_SENSORS = {
    'available_invoices_count': ('Available invoices count', None, None),
    'total_billed_amount': ('Total billed amount', 'MDL', 'monetary'),
    'annual_billed_amount': ('Annual billed amount', 'MDL', 'monetary'),
    'average_invoice_amount': ('Average invoice amount', 'MDL', 'monetary'),
    'maximum_invoice_amount': ('Maximum invoice amount', 'MDL', 'monetary'),
    'minimum_invoice_amount': ('Minimum invoice amount', 'MDL', 'monetary'),
    'paid_invoices_count': ('Paid invoices count', None, None),
    'unpaid_invoices_count': ('Unpaid invoices count', None, None),
    'last_invoice_status': ('Last invoice status', None, None),
    'weighted_average_energy_cost': ('Weighted average energy cost', 'MDL/kWh', None),
    'last_invoice_amount_change': ('Last invoice amount change', 'MDL', 'monetary'),
    'last_invoice_amount_change_percentage': ('Last invoice amount change percentage', '%', None),
}


def invoice_cutoff(months):
    today = datetime.now(timezone.utc)
    n = today.year * 12 + today.month - 1 - (months - 1)
    return f'{n // 12:04d}-{n % 12 + 1:02d}-01'


def parse_invoices(soup):
    table = soup.select_one('.bills4last table')
    if table is None:
        raise PortalError('Invoice table missing')
    result = []
    for row in table.select('tbody tr'):
        cells = [c.get_text(' ', strip=True) for c in row.find_all('td')]
        if len(cells) != 6 or not cells[4]:
            raise PortalError('Unexpected invoice row')
        amount, kwh = number(cells[2]), number(cells[3])
        if not math.isfinite(amount) or not math.isfinite(kwh):
            raise PortalError('Invalid invoice amount')
        result.append(dict(date=datetime.strptime(cells[0], '%d.%m.%Y').date().isoformat(),
                           type=cells[1], amount=amount, kwh=kwh, reference=cells[4], status=cells[5]))
    if not result:
        raise PortalError('No invoice records returned')
    return result


def collect_invoices(page, soup, months, previous, trace=None):
    trace = trace or SyncTrace()
    cutoff = invoice_cutoff(months)
    old = previous or {}
    last_full = old.get('bill_history_full_sync')
    full = True
    try:
        full = (old.get('bill_history_months') != months or not old.get('bill_history_complete')
                or old.get('bill_history_status') != 'Complete'
                or datetime.now(timezone.utc) - datetime.fromisoformat(last_full) >= timedelta(days=7))
    except (TypeError, ValueError):
        pass
    # Refresh at least two recent pages and continue through any older unpaid records.
    pending = {r['reference'] for r in old.get('bill_history', [])
               if r['date'] >= cutoff and r['status'].casefold() != 'achitata'}
    rows = {} if full else {r['reference']: r for r in old.get('bill_history', []) if r['date'] >= cutoff}
    seen = set()
    complete = False
    trace.detail('Invoice scan: ' + ('full' if full else 'incremental'))
    for index in range(1, 26):
        with trace.step(f'Invoice history: parse page {index}', verbose=True):
            check_verification(soup)
            batch = parse_invoices(soup)
        signature = tuple(r['reference'] for r in batch)
        if signature in seen:
            raise PortalError('Invoice pagination repeated a page')
        seen.add(signature)
        pending.difference_update(signature)
        for row in batch:
            if row['date'] >= cutoff:
                rows[row['reference']] = row
        next_link = page.locator('.bills4last .paginador li[rel="next"] a')
        # Do not assume strictly chronological ordering: stop on cutoff only after
        # the entire page is older, and flag the coverage as bounded by portal order.
        if not next_link.count() or all(r['date'] < cutoff for r in batch):
            complete = True
            break
        if not full and index >= 2 and not pending:
            complete = True  # previously complete cache + recent refresh
            break
        if index == 25:
            break
        time.sleep(1)
        with trace.step(f'Invoice history: load page {index + 1}', verbose=True):
            with page.expect_response(lambda r: r.url == BASE + '/office/billsajaxlast4' and r.request.method == 'POST', timeout=15000) as response:
                next_link.click(timeout=10000)
            check_portal_response(response.value)
            page.locator('.bills4last .paginador-pagina-seleccionada').filter(has_text=re.compile(r'^\s*' + str(index + 1) + r'\s*$')).wait_for(timeout=15000)
            soup = BeautifulSoup(page.content(), 'html.parser')
    return dict(bill_history=sorted(rows.values(), key=lambda r: r['date'], reverse=True),
                bill_history_months=months, bill_history_complete=complete,
                bill_history_status='Complete' if complete else 'Page limit reached',
                bill_history_last_sync=utc_now(),
                bill_history_full_sync=utc_now() if full and complete else last_full)


def add_bill_statistics(data, months):
    result = dict(data)
    result.update(dict.fromkeys(BILL_SENSORS))
    if 'bill_history' not in data:
        return result
    rows = [r for r in data['bill_history'] if r['date'] >= invoice_cutoff(months)]
    result['bill_history'] = rows
    if data.get('bill_history_months') != months:
        result['bill_history_complete'] = False
        result['bill_history_status'] = 'Configuration changed; refresh pending'
    result['available_invoices_count'] = len(rows)
    result['paid_invoices_count'] = sum(r['status'].casefold() == 'achitata' for r in rows)
    # Counts only explicit debt status, not unknown status values.
    result['unpaid_invoices_count'] = sum(r['status'].casefold() == 'datorie' for r in rows)
    energy = sorted((r for r in rows if r['type'].casefold() == 'factura pt. energie el.'), key=lambda r: r['date'], reverse=True)
    if not energy:
        return result
    amounts = [r['amount'] for r in energy]
    year = energy[0]['date'][:4]
    result.update(total_billed_amount=round(sum(amounts), 2),
                  annual_billed_amount=round(sum(r['amount'] for r in energy if r['date'][:4] == year), 2),
                  average_invoice_amount=round(sum(amounts)/len(amounts), 2),
                  maximum_invoice_amount=max(amounts), minimum_invoice_amount=min(amounts),
                  last_invoice_status=energy[0]['status'])
    kwh = sum(r['kwh'] for r in energy)
    if kwh > 0:
        result['weighted_average_energy_cost'] = round(sum(amounts)/kwh, 2)
    if len(energy) > 1:
        result['last_invoice_amount_change'] = round(amounts[0]-amounts[1], 2)
        if amounts[1] > 0:
            result['last_invoice_amount_change_percentage'] = round((amounts[0]-amounts[1])/amounts[1]*100, 2)
    return result


def read_data(o, previous=None, trace=None):
    trace = trace or SyncTrace(debug=o.get('debug', False))
    p = browser = None
    try:
        with trace.step('Browser startup'):
            p = sync_playwright().start()
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()

        def get(path, authenticated=True):
            response = page.goto(BASE + path, wait_until='domcontentloaded', timeout=30000)
            check_portal_response(response)
            soup = BeautifulSoup(page.content(), 'html.parser')
            check_verification(soup, login=not authenticated or soup.select_one('#User, #Password') is not None)
            if authenticated and not page.locator('a[href="/account/logout"]').count():
                raise PortalError('Authentication not confirmed; login or portal layout may differ', 'authentication')
            return soup

        with trace.step('Login page'):
            get('/account/login', False)
            if not page.locator('#User').is_visible() or not page.locator('#Password').is_visible():
                raise PortalError('Expected login form not found', 'login_form')
            if page.locator('.g-recaptcha, iframe[src*="recaptcha/api2/anchor"]').count():
                raise PortalError('Manual verification required (CAPTCHA)', 'verification')
        with trace.step('Login submit'):
            page.locator('#User').fill(o['username'])
            page.locator('#Password').fill(o['password'])
            page.locator('button[name="b-entra"]').click(timeout=10000)
            page.wait_for_load_state('domcontentloaded')
            soup = BeautifulSoup(page.content(), 'html.parser')
            check_verification(soup, login=soup.select_one('#User, #Password') is not None)
        with trace.step('Dashboard navigation and authentication'):
            soup = get('/office/dashboard')
        with trace.step('Dashboard data'):
            d = {}
            for h in soup.find_all('h2'):
                key = {'Datoria totală pe NLC':'balance','Avans':'advance'}.get(h.get_text(strip=True))
                if key:
                    d[key] = number(h.find_next_sibling('ul').get_text(' ', strip=True))
            if not {'balance', 'advance'} <= d.keys():
                raise PortalError('Expected balance or advance fields missing', 'dashboard_layout')
        with trace.step('Consumption navigation'):
            soup = get('/office/consumption')
        with trace.step('Consumption data'):
            t = next(t for t in soup.find_all('table') if 'Consum (kWh)' in [h.get_text(strip=True) for h in t.select('thead th')])
            rows = [[c.get_text(' ',strip=True) for c in r.find_all('td')] for r in t.select('tbody tr')]
            rows = [r for r in rows if len(r)==6]
            history = [{'period':r[0],'previous_index':number(r[1]),'index':number(r[2]),'kwh':number(r[3]),'reading_type':r[5]} for r in rows]
            history.sort(key=lambda r: datetime.strptime(r['period'],'%m.%Y'), reverse=True)
            if not history:
                raise PortalError('No consumption records returned')
            trace.detail(f'Consumption rows: {len(history)}')
            if len({r['period'] for r in history}) != len(history):
                log('Warning: repeated consumption periods; account may have multiple readings or supply points.')
            d.update(consumption=history[0]['kwh'], meter_index=history[0]['index'], period=history[0]['period'], history=history, total_12_periods=sum(r['kwh'] for r in history[:12]), average_consumption=round(sum(r['kwh'] for r in history[:12])/len(history[:12]),2))
            if len(history)>1:
                d['previous_consumption']=history[1]['kwh']
        with trace.step('Invoices navigation'):
            soup = get('/office/bills')
        with trace.step('Latest invoice data'):
            row = soup.select_one('.bills4last tbody tr')
            cells = [c.get_text(' ',strip=True) for c in row.find_all('td')]
            d.update(last_bill=number(cells[2]), bill_date=datetime.strptime(cells[0],'%d.%m.%Y').date().isoformat(), unpaid_bill=d['balance']>0)
            d['invoice_consumption'] = number(cells[3])
            if d['invoice_consumption'] > 0:
                d['average_cost'] = round(d['last_bill']/d['invoice_consumption'], 2)
        with trace.step('Invoice details: open'):
            # Open the normal invoice link; no write operations.
            page.locator('.bills4last tbody tr a').first.click(timeout=10000)
        with trace.step('Invoice details: wait for content'):
            page.locator('dl.datos-salida').wait_for(timeout=15000)
        with trace.step('Invoice details: read'):
            soup=BeautifulSoup(page.content(),'html.parser')
            check_verification(soup)
            details={dt.get_text(strip=True):dt.find_next_sibling('dd').get_text(strip=True) for dt in soup.select('dl.datos-salida dt')}
            d['due_date']=datetime.strptime(details['Data scadenței'],'%d.%m.%Y').date().isoformat()
            d['billing_period']=details['Perioada de facturare']
        months = int(o.get('invoice_history_months', 12))
        try:
            with trace.step('Invoice history'):
                d.update(collect_invoices(page, get('/office/bills'), months, previous, trace))
        except StageError as error:
            trace.history_error = error
            d.update({k:v for k,v in (previous or {}).items() if k.startswith('bill_history')})
            d['bill_history_status'] = 'Refresh failed; cached data if available'
            d['bill_history_complete'] = False
            log('Warning: invoice history refresh failed; previous history retained.')
        with trace.step('Data validation'):
            d['last_sync']=datetime.now(timezone.utc).isoformat()
            if not valid_data(d):
                raise PortalError('Incomplete or invalid portal data')
        return d
    finally:
        # Cleanup must not overwrite the useful original failure.
        for resource, method in ((browser, 'close'), (p, 'stop')):
            if resource is not None:
                try:
                    with trace.step('Browser cleanup', verbose=True):
                        getattr(resource, method)()
                except StageError:
                    log('Warning: browser cleanup failed.')

SENSORS={
 'balance':('Outstanding balance','MDL','monetary'), 'advance':('Advance','MDL','monetary'), 'last_bill':('Last bill','MDL','monetary'), 'consumption':('Last billed consumption','kWh','energy'), 'previous_consumption':('Previous billed consumption','kWh','energy'), 'meter_index':('Official meter index','kWh','energy'), 'total_12_periods':('Consumption available up to 12 periods','kWh','energy'), 'average_consumption':('Average billed consumption','kWh','energy'), 'average_cost':('Calculated average cost','MDL/kWh',None), 'bill_date':('Bill issue date',None,'date'), 'due_date':('Payment due date',None,'date'), 'period':('Billing month',None,None), 'billing_period':('Billing period',None,None), 'last_sync':('Last successful sync',None,'timestamp')}



# Statistics are derived only from the available billed periods, never live usage.
STATISTICS = {
    'consumption_change': ('Consumption change', 'kWh', 'energy'),
    'consumption_change_percentage': ('Consumption change percentage', '%', None),
    'average_daily_billed_consumption': ('Average daily billed consumption', 'kWh/day', None),
    'maximum_billed_consumption': ('Maximum billed consumption', 'kWh', 'energy'),
    'maximum_consumption_month': ('Maximum consumption month', None, None),
    'minimum_billed_consumption': ('Minimum billed consumption', 'kWh', 'energy'),
    'minimum_consumption_month': ('Minimum consumption month', None, None),
    'available_billing_periods': ('Available billing periods', None, None),
    'billing_year_consumption': ('Latest billing year consumption', 'kWh', 'energy'),
    'billing_year': ('Latest billing year', None, None),
    'billing_year_periods': ('Available periods in billing year', None, None),
}


def add_statistics(data):
    # Recalculate from cache as well as fresh snapshots; leave the raw history unchanged.
    import re
    result = dict(data)
    result.update(dict.fromkeys(STATISTICS))
    rows = sorted(data['history'], key=lambda r: datetime.strptime(r['period'], '%m.%Y'), reverse=True)
    periods = [datetime.strptime(r['period'], '%m.%Y') for r in rows]
    # Duplicate months are ambiguous: do not silently double-count them.
    if len(set(periods)) != len(periods):
        return result
    recent = rows[:12]
    result['available_billing_periods'] = len(recent)
    high = max(recent, key=lambda r: r['kwh'])
    low = min(recent, key=lambda r: r['kwh'])
    result.update(maximum_billed_consumption=high['kwh'], maximum_consumption_month=high['period'],
                  minimum_billed_consumption=low['kwh'], minimum_consumption_month=low['period'])
    year = periods[0].year
    year_rows = [r for r, date in zip(rows, periods) if date.year == year]
    result.update(billing_year=str(year), billing_year_consumption=round(sum(r['kwh'] for r in year_rows), 2),
                  billing_year_periods=len(year_rows))
    if len(rows) > 1:
        current, previous = rows[0]['kwh'], rows[1]['kwh']
        result['consumption_change'] = round(current - previous, 2)
        if previous > 0:
            result['consumption_change_percentage'] = round((current - previous) / previous * 100, 2)
    # Only match the invoice range when the invoice amount of energy and month agree.
    try:
        dates = re.fullmatch(r'\s*(\d{2}\.\d{2}\.\d{4})\s*[-–—]\s*(\d{2}\.\d{2}\.\d{4})\s*', data['billing_period'])
        if dates:
            start, end = (datetime.strptime(d, '%d.%m.%Y').date() for d in dates.groups())
            days = (end - start).days
            if (days > 0 and end.strftime('%m.%Y') == rows[0]['period']
                    and data.get('invoice_consumption') == rows[0]['kwh']):
                result['average_daily_billed_consumption'] = round(rows[0]['kwh'] / days, 2)
    except (ValueError, TypeError):
        pass
    return result


DIAGNOSTICS = {
    'connection_status': ('Connection status', None, None),
    'last_sync_duration': ('Last sync duration', 's', 'duration'),
    'last_sync_attempt': ('Last sync attempt', None, 'timestamp'),
    'last_error': ('Last error', None, None),
    'successful_sync_count': ('Successful sync count', None, None),
    'failed_sync_count': ('Failed sync count', None, None),
    'next_scheduled_sync': ('Next scheduled sync', None, 'timestamp'),
    'application_version': ('Application version', None, None),
}


DIAGNOSTIC_ICONS = {'connection_status': 'mdi:connection', 'last_sync_duration': 'mdi:timer-outline', 'last_sync_attempt': 'mdi:clock-outline', 'last_error': 'mdi:alert-circle-outline', 'successful_sync_count': 'mdi:check-circle-outline', 'failed_sync_count': 'mdi:alert-octagon-outline', 'next_scheduled_sync': 'mdi:calendar-clock', 'application_version': 'mdi:information-outline'}

def utc_now():
    return datetime.now(timezone.utc).isoformat()


def log(message):
    print(f'{utc_now()} {message}', flush=True)


def valid_data(data):
    if not isinstance(data, dict):
        return False
    required = ('balance', 'advance', 'last_bill', 'consumption', 'meter_index',
                'total_12_periods', 'average_consumption', 'bill_date', 'due_date',
                'period', 'billing_period', 'last_sync', 'unpaid_bill', 'history')
    if any(k not in data for k in required):
        return False
    if not isinstance(data['history'], list) or not data['history']:
        return False
    try:
        for key in ('balance', 'advance', 'last_bill', 'consumption', 'meter_index',
                    'total_12_periods', 'average_consumption'):
            if not math.isfinite(data[key]):
                return False
        for row in data['history']:
            datetime.strptime(row['period'], '%m.%Y')
            if not all(math.isfinite(row[k]) for k in ('previous_index', 'index', 'kwh')):
                return False
            if not isinstance(row['reading_type'], str):
                return False
        datetime.fromisoformat(data['last_sync'])
        datetime.fromisoformat(data['bill_date'])
        datetime.fromisoformat(data['due_date'])
        return isinstance(data['unpaid_bill'], bool)
    except (ValueError, TypeError, KeyError, OverflowError):
        return False


def load_cache(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if valid_data(data):
            log('Last valid data restored from cache.')
            return add_statistics(data)
        log('Invalid cache ignored.')
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        log('Cache could not be read; ignored.')
    return None


def save_cache(path, data):
    # Atomic replacement in the same persistent directory; no credentials stored.
    temporary = path.with_suffix('.tmp')
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump(data, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
    except (OSError, ValueError):
        log('Warning: persistent cache could not be saved.')
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def safe_error(error):
    _, message, _ = classify_error(error)
    return f'{error.stage}: {message}' if isinstance(error, StageError) else message


def main():
    o = json.loads(Path('/data/options.json').read_text())
    if len(o['username']) != 8 or not o['username'].isdigit() or not o['password']:
        log('Configure Premier Energy credentials.')
        return
    interval = int(o['interval_hours']) * 3600
    ident = 'premier_energy_' + hashlib.sha256(o['username'].encode()).hexdigest()[:12]
    base = ident + '/state'
    avail = ident + '/availability'
    diag_topic = ident + '/diagnostics'
    app_avail = ident + '/app_availability'
    refresh = ident + '/refresh'
    cache_path = Path('/data') / (ident + '_cache.json')
    months = int(o.get('invoice_history_months', 12))
    if not 12 <= months <= 60:
        log('Invoice history months must be between 12 and 60.')
        return
    data = load_cache(cache_path)
    if data is not None:
        data = add_bill_statistics(data, months)
    diag = {
        'connection_status': 'Starting',
        'last_sync_duration': None,
        'last_sync_attempt': None,
        'last_error': 'No errors',
        'successful_sync_count': 0,
        'failed_sync_count': 0,
        'next_scheduled_sync': utc_now(),
        'application_version': VERSION,
        'current_stage': None, 'failed_stage': None, 'error_code': None,
        'invoice_history_error': None, 'retry_count': 0,
        'sync_mode': None, 'debug_mode': bool(o.get('debug', False)),
    }
    stop = threading.Event()
    wake = threading.Event()
    connected = threading.Event()
    refresh_requested = threading.Event()
    setup_needed = threading.Event()

    def shutdown(*args):
        stop.set()
        wake.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=ident)
    if o['mqtt_username']:
        c.username_pw_set(o['mqtt_username'], o['mqtt_password'])
    # A single MQTT will is shared by all entities. Data entities additionally
    # require a valid snapshot; diagnostic entities do not.
    c.will_set(app_avail, 'offline', qos=1, retain=True)
    c.reconnect_delay_set(5, 120)

    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log('MQTT connection refused; check configuration.')
            return
        client.subscribe(refresh, qos=1)
        setup_needed.set()
        connected.set()
        wake.set()
        log('MQTT connected.')

    def on_disconnect(client, userdata, flags, reason_code, properties):
        connected.clear()
        setup_needed.set()
        wake.set()
        if not stop.is_set():
            log('MQTT disconnected; reconnect pending.')

    def on_message(client, userdata, msg):
        if msg.topic == refresh and msg.payload == b'PRESS' and not msg.retain:
            refresh_requested.set()
            wake.set()

    c.on_connect = on_connect
    c.on_disconnect = on_disconnect
    c.on_message = on_message

    def pub(topic, value):
        if not connected.is_set():
            raise RuntimeError('MQTT unavailable')
        m = c.publish(topic, value, qos=1, retain=True)
        if m.rc != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError('MQTT publish failed')
        m.wait_for_publish(timeout=15)
        if not m.is_published():
            raise RuntimeError('MQTT publish failed')

    def publish_json(topic, value):
        pub(topic, json.dumps(value, ensure_ascii=False, allow_nan=False))

    device = {'identifiers': [ident], 'name': 'Premier Energy Moldova',
              'manufacturer': 'Premier Energy Moldova', 'sw_version': VERSION}
    data_availability = [{'topic': app_avail}, {'topic': avail}]

    def discovery():
        for key, (name, unit, klass) in {**SENSORS, **STATISTICS, **BILL_SENSORS}.items():
            cfg = {'name': name, 'unique_id': ident + '_' + key, 'device': device,
                   'state_topic': base, 'availability': data_availability,
                   'availability_mode': 'all',
                   'value_template': '{{ value_json.' + key + ' | default(none) }}'}
            if unit:
                cfg['unit_of_measurement'] = unit
            if klass:
                cfg['device_class'] = klass
            if key == 'consumption':
                cfg.update(json_attributes_topic=base,
                           json_attributes_template='{{ {"history": value_json.history} | tojson }}')
            if key == 'available_invoices_count':
                cfg.update(json_attributes_topic=base, json_attributes_template='{{ {"bill_history": value_json.bill_history | default([]), "complete": value_json.bill_history_complete | default(false), "status": value_json.bill_history_status | default("Not yet available"), "last_sync": value_json.bill_history_last_sync | default(none), "months": value_json.bill_history_months | default(none)} | tojson }}')
            publish_json('homeassistant/sensor/' + ident + '/' + key + '/config', cfg)
        publish_json('homeassistant/binary_sensor/' + ident + '/unpaid_bill/config', {
            'name': 'Unpaid bill', 'unique_id': ident + '_unpaid', 'device': device,
            'state_topic': base, 'availability': data_availability,
            'availability_mode': 'all',
            'value_template': '{{ "ON" if value_json.unpaid_bill else "OFF" }}'})
        publish_json('homeassistant/button/' + ident + '/refresh/config', {
            'name': 'Refresh', 'unique_id': ident + '_refresh', 'device': device,
            'command_topic': refresh, 'payload_press': 'PRESS',
            'entity_category': 'config', 'availability_topic': app_avail})
        for key, (name, unit, klass) in DIAGNOSTICS.items():
            cfg = {'name': name, 'unique_id': ident + '_' + key, 'device': device,
                   'state_topic': diag_topic, 'availability_topic': app_avail,
                   'entity_category': 'diagnostic',
                   'icon': DIAGNOSTIC_ICONS[key],
                   'value_template': '{{ value_json.' + key + ' | default(none) }}'}
            if unit:
                cfg['unit_of_measurement'] = unit
            if klass:
                cfg['device_class'] = klass
            if key == 'last_error':
                cfg.update(json_attributes_topic=diag_topic,
                           json_attributes_template='{{ {"failed_stage": value_json.failed_stage, "error_code": value_json.error_code, "invoice_history_error": value_json.invoice_history_error, "retry_count": value_json.retry_count, "sync_mode": value_json.sync_mode, "debug_mode": value_json.debug_mode} | tojson }}')
            publish_json('homeassistant/sensor/' + ident + '/' + key + '/config', cfg)

    def publish_snapshot():
        if data is not None:
            publish_json(base, data)
            pub(avail, 'online')
        else:
            pub(avail, 'offline')
        publish_json(diag_topic, diag)

    next_due = time.monotonic()
    last_attempt = None
    retries = 0
    c.connect_async(o['mqtt_host'], o['mqtt_port'], 60)
    c.loop_start()
    log(f'Premier Energy Moldova {VERSION} started.')
    web = None
    try:
        try:
            web = start_web(lambda: data, VERSION, get_diagnostics=lambda: dict(diag))
            log('Ingress web interface listening on port 8099.')
        except OSError:
            log('Warning: Ingress web interface could not start; MQTT remains active.')
        while not stop.is_set():
            wake.clear()
            if not connected.is_set():
                wake.wait(1)
                continue
            try:
                if setup_needed.is_set():
                    setup_needed.clear()
                    pub(app_avail, 'offline')
                    discovery()
                    publish_snapshot()
                    pub(app_avail, 'online')
                now = time.monotonic()
                earliest = last_attempt + MIN_ATTEMPT_INTERVAL if last_attempt is not None else now
                target = max(earliest, now if refresh_requested.is_set() else next_due)
                if target > now:
                    wake.wait(min(target - now, 60))
                    continue
                if stop.is_set():
                    break
                refresh_requested.clear()
                diag['connection_status'] = 'Synchronizing'
                diag['last_sync_attempt'] = utc_now()
                diag['next_scheduled_sync'] = None
                diag['current_stage'] = 'Starting'
                diag['sync_mode'] = 'Initial (no cache)' if data is None else 'Cached snapshot available'
                publish_json(diag_topic, diag)
                last_attempt = time.monotonic()
                trace = SyncTrace(diag, debug=diag['debug_mode'])
                diag['current_stage'] = None
                log(f"Synchronization started. Mode: {diag['sync_mode']}; retry {retries}/{len(RETRY_DELAYS)}.")
                failure = None
                try:
                    fresh = read_data(o, data, trace)
                    with trace.step('Statistics and cache'):
                        if not valid_data(fresh):
                            raise PortalError('Incomplete or invalid portal data')
                        candidate = add_bill_statistics(add_statistics(fresh), months)
                        save_cache(cache_path, candidate)
                except Exception as error:
                    code, message, retryable = classify_error(error)
                    failure = error if isinstance(error, StageError) else StageError('Synchronization', message, code, retryable)
                    diag['connection_status'] = 'Error'
                    diag['failed_sync_count'] += 1
                    log('Synchronization failed: ' + safe_error(failure))
                else:
                    data = candidate
                    diag['connection_status'] = 'Connected'
                    diag['successful_sync_count'] += 1
                    failure = trace.history_error
                    log('Synchronization successful.' if failure is None else 'Synchronization successful; invoice history refresh incomplete.')
                diag['last_error'] = safe_error(failure) if failure is not None else 'No errors'
                diag['failed_stage'] = failure.stage if failure is not None else None
                diag['error_code'] = failure.code if failure is not None else None
                diag['invoice_history_error'] = safe_error(trace.history_error) if trace.history_error is not None else None
                diag['current_stage'] = None
                diag['last_sync_duration'] = round(time.monotonic() - last_attempt, 2)
                delay, retries = retry_schedule(interval, retries, failure)
                next_due = time.monotonic() + delay
                diag['retry_count'] = retries
                diag['next_scheduled_sync'] = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
                log(f"Synchronization duration: {diag['last_sync_duration']} s.")
                if retries:
                    log(f'Automatic retry {retries}/{len(RETRY_DELAYS)} scheduled in {delay // 60} minutes.')
                if not stop.is_set():
                    log('MQTT snapshot publishing.')
                    publish_snapshot()
                    log('MQTT snapshot published.')
            except Exception:
                # Broker failures must not be counted as portal failures or
                # trigger a new portal login before the scheduled attempt.
                log('MQTT publishing or setup failed; retry pending.')
                setup_needed.set()
                stop.wait(5)
    finally:
        if web is not None:
            web.shutdown()
            web.server_close()
        if connected.is_set():
            try:
                pub(app_avail, 'offline')
                pub(avail, 'offline')
            except Exception:
                pass
        c.disconnect()
        c.loop_stop()
        log('Application stopped.')


if __name__ == '__main__':
    main()
