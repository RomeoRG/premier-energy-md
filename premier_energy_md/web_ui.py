"""Read-only CSV exports through Home Assistant Ingress."""
import csv
import io
import html
import threading
from collections import defaultdict
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlsplit, parse_qs
from datetime import datetime
from decimal import Decimal

EXPORTS = {
    'consumption.csv': ('billing_month', 'previous_index', 'meter_index', 'kwh', 'reading_type'),
    'invoices.csv': ('issue_date', 'invoice_type', 'amount_mdl', 'kwh', 'status'),
    'monthly_summary.csv': ('month', 'billed_consumption_kwh', 'invoice_energy_kwh', 'energy_invoice_amount_mdl', 'calculated_mdl_per_kwh'),
}


def safe_cell(value):
    # Do not let portal strings become spreadsheet formulas. Numeric negatives are safe.
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
        return "'" + value
    if isinstance(value, str) and value.startswith(('\t', '\r', '\n')):
        return "'" + value
    return value


def export_csv(name, data, fmt='eu'):
    if fmt not in ('eu', 'std'):
        raise ValueError('Unknown CSV format')

    def format_cell(value):
        if isinstance(value, (float, Decimal)):
            text = format(Decimal(str(value)), 'f')
            return text.replace('.', ',') if fmt == 'eu' else text
        return safe_cell(value)

    history = data.get('history', [])
    invoices = data.get('bill_history', [])
    if name == 'consumption.csv':
        rows = [(datetime.strptime(r['period'], '%m.%Y').strftime('%Y-%m'), r['previous_index'], r['index'], r['kwh'], r['reading_type']) for r in history]
        rows.sort(reverse=True)
    elif name == 'invoices.csv':
        rows = [(r['date'], r['type'], r['amount'], r['kwh'], r['status']) for r in invoices]
        rows.sort(reverse=True)
    elif name == 'monthly_summary.csv':
        consumption = defaultdict(list)
        bills = defaultdict(list)
        for r in history:
            consumption[datetime.strptime(r['period'], '%m.%Y').strftime('%Y-%m')].append(r['kwh'])
        for r in invoices:
            if r['type'].casefold() == 'factura pt. energie el.':
                bills[r['date'][:7]].append(r)
        rows = []
        for month in sorted(set(consumption) | set(bills), reverse=True):
            amounts = bills.get(month, [])
            cost = sum((Decimal(str(r['amount'])) for r in amounts), Decimal(0)) if amounts else None
            kwh = sum((Decimal(str(r['kwh'])) for r in amounts), Decimal(0)) if amounts else None
            daily = consumption.get(month, [])
            # Duplicate consumption periods are ambiguous; leave blank rather than double count.
            rows.append((month, daily[0] if len(daily) == 1 else None, kwh, cost,
                         round(cost / kwh, 2) if kwh is not None and kwh > 0 else None))
    else:
        raise ValueError('Unknown export')
    out = io.StringIO(newline='')
    writer = csv.writer(out, delimiter=';' if fmt == 'eu' else ',', lineterminator='\r\n')
    writer.writerow(EXPORTS[name])
    for row in rows:
        writer.writerow([format_cell(v) for v in row])
    return out.getvalue().encode('utf-8-sig')


def page_html(data, version, fmt='eu', diagnostics=None, tab='overview', theme='auto'):
    esc = lambda value: html.escape(str(value), quote=True)
    d = data or {}
    diag = diagnostics or {}
    tabs = [('overview','Overview'),('consumption','Consumption'),('billing','Billing'),('export','Export'),('diagnostics','Diagnostics')]
    def val(key, unit='', source=None):
        v = (d if source is None else source).get(key)
        if v is None: return '—'
        if isinstance(v, (int,float)) and not isinstance(v,bool):
            v = f'{v:,.2f}' if unit.startswith('MDL') else f'{v:,.2f}'.rstrip('0').rstrip('.')
        return esc(v) + (' '+esc(unit) if unit else '')
    def card(label,key,unit=''):
        tone = 'debt' if key in ('balance','unpaid_invoices_count') and d.get(key,0) else 'positive' if key == 'paid_invoices_count' or (key == 'consumption_change_percentage' and (d.get(key) or 0)<0) else ''
        return f'<article class="{tone}"><small>{esc(label)}</small><strong>{val(key,unit)}</strong></article>' 
    def chart(title, points, unit):
        if not points: return f'<section><h2>{esc(title)}</h2><p>No data available.</p></section>'
        top = max([v for _,v in points]+[1]); bottom = min([v for _,v in points]+[0]); span=top-bottom
        zero=top/span*100
        bars=[]
        for i,(m,v) in enumerate(points):
            y=(top-max(v,0))/span*100; h=abs(v)/span*100
            label=f'{v:,.2f}' if unit=='MDL' else f'{v:g}'
            bars.append(f'<div class="column"><div class="plot" title="{esc(m)}: {esc(label)} {esc(unit)}"><div class="zero" style="top:{zero:.2f}%"></div><div class="vbar {"latest" if i==len(points)-1 else ""}" style="top:{y:.2f}%;height:{h:.2f}%"></div></div><b>{esc(label)}</b><small>{esc(m)}</small></div>')
        return f'<section><h2>{esc(title)} <small>{esc(unit)}</small></h2><div class="chart-scroll"><div class="columns" style="min-width:{max(0,len(points)*64)}px">{"".join(bars)}</div></div></section>'
    def table(headers, rows):
        def cell(x):
            text=str(x if x is not None else '—'); tone='positive' if text.casefold() in ('achitata','achitată','connected','no errors') else 'debt' if text.casefold() in ('datorie','error') else ''
            return f'<td class="{tone}">{esc(text)}</td>'
        return '<div class="scroll"><table><thead><tr>'+''.join(f'<th>{esc(x)}</th>' for x in headers)+'</tr></thead><tbody>'+''.join('<tr>'+''.join(cell(x) for x in row)+'</tr>' for row in rows)+'</tbody></table></div>'
    consumption = []
    for r in d.get('history',[]):
        try: consumption.append((datetime.strptime(r['period'],'%m.%Y').strftime('%Y-%m'),float(r['kwh'])))
        except (ValueError,TypeError,KeyError): continue
    consumption.sort()
    bills = d.get('bill_history',[])
    costs = defaultdict(Decimal)
    for r in bills:
        if r['type'].casefold() == 'factura pt. energie el.': costs[r['date'][:7]] += Decimal(str(r['amount']))
    cost_points = [(m,float(v)) for m,v in sorted(costs.items())]
    icons = {'overview':'▦','consumption':'▥','billing':'▤','export':'↓','diagnostics':'⚙'}
    nav = ''.join(f'<a href="./?tab={key}&amp;format={fmt}&amp;theme={theme}" aria-current="{"page" if key==tab else "false"}">{icons[key]} {label}</a>' for key,label in tabs)
    if tab == 'diagnostics':
        labels = [('connection_status','Connection status'),('last_error','Last error / warning'),('current_stage','Current stage'),('failed_stage','Failed stage'),('error_code','Error code'),('invoice_history_error','Invoice history warning'),('sync_mode','Sync mode'),('retry_count','Automatic retry pending (0 = none)'),('debug_mode','Debug mode'),('last_sync_attempt','Last attempt (UTC)'),('last_sync_duration','Duration (s)'),('successful_sync_count','Successful syncs'),('failed_sync_count','Failed syncs'),('next_scheduled_sync','Next sync (UTC)'),('application_version','Version')]
        content = '<section><h2>Diagnostics</h2>'+table(['Parameter','Value'],[(label,diag.get(key)) for key,label in labels])+'</section>'
    elif not d:
        content = '<section><h2>No synchronized data yet</h2><p>Reload after the first successful synchronization.</p></section>'
    elif tab == 'consumption':
        content = '<div class="grid">'+''.join(card(*x) for x in [('Latest billed consumption','consumption','kWh'),('Average per billed period','average_consumption','kWh'),('Daily billed average','average_daily_billed_consumption','kWh/day'),('Billing year total','billing_year_consumption','kWh'),('Maximum period','maximum_billed_consumption','kWh'),('Minimum period','minimum_billed_consumption','kWh'),('Official meter index','meter_index','kWh'),('Change from previous period','consumption_change_percentage','%')])+'</div>'+chart('Monthly billed consumption',consumption,'kWh')+'<section><h2>Meter readings</h2>'+table(['Period','Previous index','Index','kWh','Reading type'],[(r.get('period'),r.get('previous_index'),r.get('index'),r.get('kwh'),r.get('reading_type')) for r in d.get('history',[])])+'</section>'
    elif tab == 'billing':
        content = '<div class="grid">'+''.join(card(*x) for x in [('Total energy invoiced','total_billed_amount','MDL'),('Billing year total','annual_billed_amount','MDL'),('Average energy invoice','average_invoice_amount','MDL'),('Weighted calculated cost','weighted_average_energy_cost','MDL/kWh'),('Paid invoices','paid_invoices_count'),('Unpaid invoices','unpaid_invoices_count')])+'</div>'+chart('Energy invoices by issue month',cost_points,'MDL')+'<section><h2>Invoice history</h2>'+table(['Issue date','Type','Amount (MDL)','kWh','Status'],[(r.get('date'),r.get('type'),r.get('amount'),r.get('kwh'),r.get('status')) for r in bills])+'<p class="note">Advance invoices are listed but excluded from energy cost statistics. Invoice status is not payment transaction history.</p></section>'
    elif tab == 'export':
        formats = ' '.join(f'<a class="button" href="./?tab=export&amp;format={key}&amp;theme={theme}" aria-current="{"page" if key==fmt else "false"}">{label}</a>' for key,label in [('eu','European – Excel (RO/RU)'),('std','International – CSV')])
        links = ''.join(f'<article><small>{name}</small><p>{desc}</p><a class="button" href="./{name}?format={fmt}">↓ Download CSV</a></article>' for name,desc in zip(EXPORTS,('Meter readings and consumption','Invoice amounts and status','Monthly consumption and costs')))
        content = f'<section><h2>Export CSV</h2><div class="links">{formats}</div><p>Selected format: {"European" if fmt=="eu" else "International"}</p><div class="grid">{links}</div><p class="note">Exports use the last valid snapshot. Monthly summary groups consumption by billing month and invoices by issue month; blank cells mean missing or ambiguous data.</p></section>'
    else:
        content = '<div class="grid">'+''.join(card(*x) for x in [('Outstanding balance','balance','MDL'),('Last invoice','last_bill','MDL'),('Payment due date','due_date'),('Latest billed consumption','consumption','kWh'),('Advance','advance','MDL'),('Change from previous period','consumption_change_percentage','%')])+'</div>'+chart('Monthly billed consumption',consumption,'kWh')+chart('Energy invoices by issue month',cost_points,'MDL')
    status = esc(diag.get('connection_status','Unknown'))
    status_class = 'positive' if status == 'Connected' else 'debt' if status == 'Error' else ''
    theme_links = ' '.join(f'<a href="./?tab={tab}&amp;format={fmt}&amp;theme={k}" aria-current="{"page" if k==theme else "false"}">{k.title()}</a>' for k in ('auto','light','dark'))
    def stamp(key):
        try: return esc(datetime.fromisoformat(d[key]).strftime('%d %b %Y · %H:%M UTC'))
        except (KeyError,ValueError,TypeError): return '—'
    warning = '<p class="warning">Showing last valid data; current synchronization is not confirmed.</p>' if status != 'Connected' else ''
    meta = f'<p class="note">Last successful data sync (UTC): {stamp("last_sync")} · Invoice history: {val("bill_history_status")} · {val("bill_history_months","months")} · Invoice refresh (UTC): {stamp("bill_history_last_sync")}</p>'
    return f'''<!doctype html><html lang="en" data-theme="{theme}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Premier Energy Moldova</title><style>
:root{{color-scheme:light dark;--bg:#eff3f7;--panel:#fff;--ink:#193851;--muted:#52677a;--border:#d7e0e9;--track:#e1e8ef;--bar:#39779f}}*{{box-sizing:border-box}}body{{font:15px system-ui,sans-serif;margin:0;background:var(--bg);color:var(--ink)}}main{{max-width:1120px;margin:auto;padding:20px}}header{{display:flex;justify-content:space-between;align-items:center;gap:12px}}h1{{font-size:24px;margin:0}}h2{{font-size:19px;margin:0 0 16px}}nav,.links{{display:flex;flex-wrap:wrap;gap:8px;margin:16px 0}}nav a,.button{{color:var(--ink);background:var(--panel);border:1px solid var(--border);border-radius:8px;padding:10px 14px;text-decoration:none}}a[aria-current="page"]{{border-color:#25866c;box-shadow:inset 0 -3px #25866c}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:12px}}article,section{{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:18px}}section{{margin-top:14px}}small,.note{{color:var(--muted)}}article strong{{display:block;font-size:24px;margin-top:8px;overflow-wrap:anywhere}}.barrow{{display:grid;grid-template-columns:70px minmax(30px,1fr) 110px;gap:10px;align-items:center;margin:8px 0}}.barrow b{{font-size:13px;text-align:right}}.track{{background:var(--track);height:14px;border-radius:4px;overflow:hidden}}.bar{{height:100%;background:var(--bar);border-radius:4px}}.scroll{{overflow-x:auto}}table{{width:100%;border-collapse:collapse;text-align:left}}th,td{{padding:10px;border-bottom:1px solid var(--border);white-space:nowrap}}.warning{{border-left:4px solid #e19536;padding:10px}}@media(prefers-color-scheme:dark){{:root{{--bg:#141b24;--panel:#202a36;--ink:#e2e8f0;--muted:#b7c5d4;--border:#394655;--track:#344354;--bar:#64a4cc}}}}@media(max-width:480px){{main{{padding:12px}}h1{{font-size:20px}}article strong{{font-size:20px}}.grid{{grid-template-columns:repeat(2,minmax(0,1fr))}}.barrow{{grid-template-columns:64px minmax(20px,1fr) 95px;gap:6px}}}}

.grid{{grid-template-columns:repeat(3,minmax(0,1fr))}}article,section{{padding:14px}}article strong{{font-size:22px}}main{{max-width:1080px}}.positive{{color:#13805c}}.debt{{color:#b45a12}}.brand{{display:flex;align-items:center;gap:12px}}.theme a{{color:var(--ink);text-decoration:none;padding:5px}}.chart-scroll{{overflow-x:auto}}.columns{{display:flex;gap:8px;align-items:stretch}}.column{{flex:1;min-width:0;text-align:center}}.column b,.column small{{display:block;font-size:11px;margin-top:5px;white-space:nowrap}}.plot{{height:145px;position:relative;background:repeating-linear-gradient(to top,var(--track) 0 1px,transparent 1px 25%);border-radius:4px}}.vbar{{position:absolute;left:18%;width:64%;background:var(--bar);border-radius:3px;min-height:1px}}.vbar.latest{{background:#299b7b}}.zero{{position:absolute;width:100%;border-top:1px solid var(--muted)}}.status{{display:flex;gap:12px;align-items:center;flex-wrap:wrap}}.note{{font-size:12px}}html[data-theme="light"]{{--bg:#eff3f7;--panel:#fff;--ink:#193851;--muted:#52677a;--border:#d7e0e9;--track:#e1e8ef;--bar:#39779f;color-scheme:light}}html[data-theme="dark"]{{--bg:#141b24;--panel:#202a36;--ink:#e2e8f0;--muted:#b7c5d4;--border:#394655;--track:#344354;--bar:#64a4cc;color-scheme:dark}}html[data-theme="dark"] .positive{{color:#50d6a5}}html[data-theme="dark"] .debt{{color:#ffb36e}}@media(prefers-color-scheme:dark){{html:not([data-theme="light"]) .positive{{color:#50d6a5}}html:not([data-theme="light"]) .debt{{color:#ffb36e}}}}@media(max-width:650px){{.grid{{grid-template-columns:repeat(2,minmax(0,1fr))}}header{{flex-wrap:wrap}}article strong{{font-size:19px}}}}@media(max-width:340px){{.grid{{grid-template-columns:1fr}}}}
</style></head><body><main><header><div class="brand"><svg width="44" height="28" viewBox="0 0 110 55" aria-hidden="true"><path d="M4 50 V5 H34 C58 5 58 32 34 32 H13 V50 Z M13 14 V23 H34 C45 23 45 14 34 14 Z" fill="#5489b3" fill-rule="evenodd"/><rect x="59" y="5" width="47" height="10" fill="#30be82"/><rect x="59" y="23" width="47" height="10" fill="#ff9345"/><rect x="59" y="40" width="47" height="10" fill="#5489b3"/></svg><div><h1>Premier Energy Moldova</h1><small>Unofficial · Read-only · Billed data, not live measurements</small></div></div><div><span>v{esc(version)}</span><div class="theme">{theme_links}</div></div></header><nav aria-label="Dashboard">{nav}</nav><p class="status"><b class="{status_class}">● {status}</b> · <a href="./?tab={tab}&amp;format={fmt}&amp;theme={theme}" style="color:inherit">Reload view</a></p>{warning}{meta}{content}</main></body></html>'''.encode('utf-8')


def start_web(get_snapshot, version, *, bind='0.0.0.0', port=8099, allowed='172.30.32.2', get_diagnostics=None):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(5)
            super().setup()

        def log_message(self, *args):
            pass  # Do not log URLs or billing information.

        def respond(self, status, payload, kind='text/plain; charset=utf-8', filename=None):
            self.send_response(status)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(payload)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'")
            if filename:
                self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if self.client_address[0] != allowed:
                self.respond(403, b'Ingress access required')
                return
            url = urlsplit(self.path)
            path = url.path
            fmt = parse_qs(url.query).get('format', ['eu'])[0]
            if fmt not in ('eu', 'std'):
                self.respond(400, b'Unknown CSV format')
                return
            theme = parse_qs(url.query).get('theme', ['auto'])[0]
            if theme not in ('auto','light','dark'):
                self.respond(400, b'Unknown theme')
                return
            data = get_snapshot()
            if path == '/':
                tab = parse_qs(url.query).get('tab', ['overview'])[0]
                if tab not in ('overview', 'consumption', 'billing', 'export', 'diagnostics'):
                    self.respond(400, b'Unknown dashboard tab')
                    return
                self.respond(200, page_html(data, version, fmt, get_diagnostics() if get_diagnostics else None, tab, theme), 'text/html; charset=utf-8')
            elif path.lstrip('/') in EXPORTS and path.count('/') == 1:
                if data is None or (path != '/consumption.csv' and 'bill_history' not in data):
                    self.respond(503, b'No synchronized data available for this export')
                    return
                name = path[1:]
                try:
                    payload = export_csv(name, data, fmt)
                except (ValueError, TypeError, KeyError, ArithmeticError):
                    self.respond(503, b'Invalid cached export data')
                    return
                self.respond(200, payload, 'text/csv; charset=utf-8', name)
            else:
                self.respond(404, b'Not found')

    server = HTTPServer((bind, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name='ingress').start()
    return server
