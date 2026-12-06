import json
import os
import math
import time
import signal
import threading
import hashlib
from datetime import datetime, timezone, timedelta
from pathlib import Path
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as BrowserTimeout
import paho.mqtt.client as mqtt

BASE = 'https://oficiulonline.premierenergy.md'
VERSION = '0.1.0'
MIN_ATTEMPT_INTERVAL = 60


class PortalError(RuntimeError):
    pass

def number(s):
    return float(s.replace('Lei', '').replace(' ', '').replace(',', '.'))

def read_data(o):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            def get(path, authenticated=True):
                r = page.goto(BASE + path, wait_until='domcontentloaded', timeout=30000)
                if not r or r.status != 200:
                    raise PortalError('Portal unavailable')
                if authenticated and not page.locator('a[href="/account/logout"]').count():
                    raise PortalError('Authentication required')
                return BeautifulSoup(page.content(), 'html.parser')
            get('/account/login', False)
            if not page.locator('#User').is_visible() or not page.locator('#Password').is_visible() or page.locator('.g-recaptcha, iframe[src*="recaptcha/api2/anchor"]').count():
                raise PortalError('Manual verification required')
            page.locator('#User').fill(o['username'])
            page.locator('#Password').fill(o['password'])
            page.locator('button[name="b-entra"]').click(timeout=10000)
            page.wait_for_load_state('domcontentloaded')
            s = get('/office/dashboard')
            d = {}
            for h in s.find_all('h2'):
                key = {'Datoria totală pe NLC':'balance','Avans':'advance'}.get(h.get_text(strip=True))
                if key: d[key] = number(h.find_next_sibling('ul').get_text(' ', strip=True))
            s = get('/office/consumption')
            t = next(t for t in s.find_all('table') if 'Consum (kWh)' in [h.get_text(strip=True) for h in t.select('thead th')])
            rows = [[c.get_text(' ',strip=True) for c in r.find_all('td')] for r in t.select('tbody tr')]
            rows = [r for r in rows if len(r)==6]
            history = [{'period':r[0],'previous_index':number(r[1]),'index':number(r[2]),'kwh':number(r[3]),'reading_type':r[5]} for r in rows]
            history.sort(key=lambda r: datetime.strptime(r['period'],'%m.%Y'), reverse=True)
            if not history:
                raise PortalError('No consumption records returned')
            d.update(consumption=history[0]['kwh'], meter_index=history[0]['index'], period=history[0]['period'], history=history, total_12_periods=sum(r['kwh'] for r in history[:12]), average_consumption=round(sum(r['kwh'] for r in history[:12])/len(history[:12]),2))
            if len(history)>1: d['previous_consumption']=history[1]['kwh']
            s = get('/office/bills')
            row = s.select_one('.bills4last tbody tr')
            cells = [c.get_text(' ',strip=True) for c in row.find_all('td')]
            d.update(last_bill=number(cells[2]), bill_date=datetime.strptime(cells[0],'%d.%m.%Y').date().isoformat(), unpaid_bill=d['balance']>0)
            d['invoice_consumption'] = number(cells[3])
            if d['invoice_consumption'] > 0: d['average_cost'] = round(d['last_bill']/d['invoice_consumption'], 2)
            # Open the normal invoice link; no write operations.
            page.locator('.bills4last tbody tr a').first.click(timeout=10000)
            page.locator('dl.datos-salida').wait_for(timeout=15000)
            s=BeautifulSoup(page.content(),'html.parser')
            details={dt.get_text(strip=True):dt.find_next_sibling('dd').get_text(strip=True) for dt in s.select('dl.datos-salida dt')}
            d['due_date']=datetime.strptime(details['Data scadenței'],'%d.%m.%Y').date().isoformat()
            d['billing_period']=details['Perioada de facturare']
            d['last_sync']=datetime.now(timezone.utc).isoformat()
            if not valid_data(d):
                raise PortalError('Incomplete or invalid portal data')
            return d
        finally:
            browser.close()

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
    if isinstance(error, PortalError):
        return str(error)
    if isinstance(error, BrowserTimeout):
        return 'Portal or browser timeout'
    if isinstance(error, (ValueError, KeyError, IndexError, StopIteration, AttributeError, TypeError)):
        return 'Unexpected portal data format'
    return 'Portal or browser operation failed'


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
    data = load_cache(cache_path)
    diag = {
        'connection_status': 'Starting',
        'last_sync_duration': None,
        'last_sync_attempt': None,
        'last_error': 'No errors',
        'successful_sync_count': 0,
        'failed_sync_count': 0,
        'next_scheduled_sync': utc_now(),
        'application_version': VERSION,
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
        for key, (name, unit, klass) in {**SENSORS, **STATISTICS}.items():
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
    c.connect_async(o['mqtt_host'], o['mqtt_port'], 60)
    c.loop_start()
    log(f'Premier Energy Moldova {VERSION} started.')
    try:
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
                publish_json(diag_topic, diag)
                last_attempt = time.monotonic()
                log('Synchronization started.')
                try:
                    fresh = read_data(o)
                    if not valid_data(fresh):
                        raise PortalError('Incomplete or invalid portal data')
                except Exception as error:
                    diag['connection_status'] = 'Error'
                    diag['last_error'] = safe_error(error)
                    diag['failed_sync_count'] += 1
                    log('Synchronization failed: ' + diag['last_error'])
                else:
                    data = add_statistics(fresh)
                    save_cache(cache_path, data)
                    diag['connection_status'] = 'Connected'
                    diag['last_error'] = 'No errors'
                    diag['successful_sync_count'] += 1
                    log('Synchronization successful.')
                diag['last_sync_duration'] = round(time.monotonic() - last_attempt, 2)
                next_due = time.monotonic() + interval
                diag['next_scheduled_sync'] = (datetime.now(timezone.utc) + timedelta(seconds=interval)).isoformat()
                log(f"Synchronization duration: {diag['last_sync_duration']} s.")
                if not stop.is_set():
                    publish_snapshot()
            except Exception:
                # Broker failures must not be counted as portal failures or
                # trigger a new portal login before the scheduled attempt.
                log('MQTT publishing or setup failed; retry pending.')
                setup_needed.set()
                stop.wait(5)
    finally:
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
