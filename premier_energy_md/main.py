import json
import time
import signal
import threading
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
import paho.mqtt.client as mqtt

BASE = 'https://oficiulonline.premierenergy.md'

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
                    raise RuntimeError('Portal unavailable')
                if authenticated and not page.locator('a[href="/account/logout"]').count():
                    raise RuntimeError('Authentication required')
                return BeautifulSoup(page.content(), 'html.parser')
            get('/account/login', False)
            if not page.locator('#User').is_visible() or not page.locator('#Password').is_visible() or page.locator('.g-recaptcha, iframe[src*="recaptcha/api2/anchor"]').count():
                raise RuntimeError('Manual verification required')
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
            d.update(consumption=history[0]['kwh'], meter_index=history[0]['index'], period=history[0]['period'], history=history, total_12_periods=sum(r['kwh'] for r in history[:12]), average_consumption=round(sum(r['kwh'] for r in history[:12])/len(history[:12]),2))
            if len(history)>1: d['previous_consumption']=history[1]['kwh']
            s = get('/office/bills')
            row = s.select_one('.bills4last tbody tr')
            cells = [c.get_text(' ',strip=True) for c in row.find_all('td')]
            d.update(last_bill=number(cells[2]), bill_date=datetime.strptime(cells[0],'%d.%m.%Y').date().isoformat(), unpaid_bill=d['balance']>0)
            if number(cells[3])>0: d['average_cost']=round(d['last_bill']/number(cells[3]), 2)
            # Open the normal invoice link; no write operations.
            page.locator('.bills4last tbody tr a').first.click(timeout=10000)
            page.locator('dl.datos-salida').wait_for(timeout=15000)
            s=BeautifulSoup(page.content(),'html.parser')
            details={dt.get_text(strip=True):dt.find_next_sibling('dd').get_text(strip=True) for dt in s.select('dl.datos-salida dt')}
            d['due_date']=datetime.strptime(details['Data scadenței'],'%d.%m.%Y').date().isoformat()
            d['billing_period']=details['Perioada de facturare']
            d['last_sync']=datetime.now(timezone.utc).isoformat()
            return d
        finally:
            browser.close()

SENSORS={
 'balance':('Outstanding balance','MDL','monetary'), 'advance':('Advance','MDL','monetary'), 'last_bill':('Last bill','MDL','monetary'), 'consumption':('Last billed consumption','kWh','energy'), 'previous_consumption':('Previous billed consumption','kWh','energy'), 'meter_index':('Official meter index','kWh','energy'), 'total_12_periods':('Consumption available up to 12 periods','kWh','energy'), 'average_consumption':('Average billed consumption','kWh','energy'), 'average_cost':('Calculated average cost','MDL/kWh',None), 'bill_date':('Bill issue date',None,'date'), 'due_date':('Payment due date',None,'date'), 'period':('Billing month',None,None), 'billing_period':('Billing period',None,None), 'last_sync':('Last successful sync',None,'timestamp')}

def main():
    o=json.loads(Path('/data/options.json').read_text())
    if len(o['username'])!=8 or not o['username'].isdigit() or not o['password']:
        print('Configure Premier Energy credentials.'); return
    ident='premier_energy_'+hashlib.sha256(o['username'].encode()).hexdigest()[:12]
    base=ident+'/state'; avail=ident+'/availability'; refresh=ident+'/refresh'
    stop=threading.Event(); wake=threading.Event(); connected=threading.Event()
    def shutdown(*args):
        stop.set(); wake.set()
    signal.signal(signal.SIGTERM,shutdown); signal.signal(signal.SIGINT,shutdown)
    c=mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=ident)
    if o['mqtt_username']: c.username_pw_set(o['mqtt_username'],o['mqtt_password'])
    c.will_set(avail,'offline',qos=1,retain=True)
    c.reconnect_delay_set(5,120)
    def on_connect(client, userdata, flags, reason_code, properties):
        if not reason_code.is_failure:
            client.subscribe(refresh,qos=1); connected.set(); wake.set()
    def on_disconnect(client, userdata, flags, reason_code, properties):
        connected.clear()
    def on_message(client, userdata, msg):
        if msg.topic==refresh and msg.payload==b'PRESS' and not msg.retain: wake.set()
    c.on_connect=on_connect; c.on_disconnect=on_disconnect; c.on_message=on_message
    c.connect_async(o['mqtt_host'],o['mqtt_port'],60); c.loop_start()
    def pub(topic,value):
        m=c.publish(topic,value,qos=1,retain=True); m.wait_for_publish(timeout=15)
        if not m.is_published(): raise RuntimeError('MQTT publish failed')
    device={'identifiers':[ident],'name':'Premier Energy Moldova','manufacturer':'Premier Energy Moldova'}
    def discovery():
        for key,(name,unit,klass) in SENSORS.items():
            cfg={'name':name,'unique_id':ident+'_'+key,'device':device,'state_topic':base,'availability_topic':avail,'value_template':'{{ value_json.'+key+' | default(none) }}'}
            if unit: cfg['unit_of_measurement']=unit
            if klass: cfg['device_class']=klass
            if key=='consumption': cfg.update(json_attributes_topic=base,json_attributes_template='{{ {"history": value_json.history} | tojson }}')
            pub('homeassistant/sensor/'+ident+'/'+key+'/config',json.dumps(cfg))
        pub('homeassistant/binary_sensor/'+ident+'/unpaid_bill/config',json.dumps({'name':'Unpaid bill','unique_id':ident+'_unpaid','device':device,'state_topic':base,'availability_topic':avail,'value_template':'{{ "ON" if value_json.unpaid_bill else "OFF" }}'}))
        pub('homeassistant/button/'+ident+'/refresh/config',json.dumps({'name':'Refresh','unique_id':ident+'_refresh','device':device,'command_topic':refresh,'payload_press':'PRESS','entity_category':'config'}))
    last_attempt=0.0
    try:
        while not stop.is_set():
            if not connected.wait(1): continue
            wake.clear()
            delay=max(0,60-(time.monotonic()-last_attempt)) if last_attempt else 0
            if stop.wait(delay): break
            try:
                pub(avail,'offline'); discovery()
                last_attempt=time.monotonic()
                data=read_data(o)
                if stop.is_set(): break
                pub(base,json.dumps(data)); pub(avail,'online'); print('Synchronization successful.')
            except Exception as e:
                try: pub(avail,'offline')
                except Exception: pass
                print('Synchronization failed:',type(e).__name__)
            wake.wait(o['interval_hours']*3600)
    finally:
        if connected.is_set():
            try: pub(avail,'offline')
            except Exception: pass
        c.disconnect(); c.loop_stop()

if __name__=='__main__': main()
