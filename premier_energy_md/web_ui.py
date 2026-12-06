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
            text = format(value, 'f')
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


def page_html(data, version, fmt='eu'):
    esc = lambda value: html.escape(str(value), quote=True)
    if data is None:
        content = '<p>No synchronized data yet. Reload after the first successful synchronization.</p>'
    else:
        links = ''.join(f'<a class="button" href="./{name}?format={fmt}">{name}</a>' for name in EXPORTS)
        formats = ' · '.join(f'<a class="button" href="./?format={key}" aria-current="{'true' if key == fmt else 'false'}">{label}</a>' for key, label in [('eu', 'European – Excel (RO/RU)'), ('std', 'International – CSV')])
        content = f'''<div class="grid"><section><small>Latest billed consumption</small><h2>{esc(data.get('consumption', '—'))} kWh</h2></section><section><small>Outstanding balance</small><h2>{esc(data.get('balance', '—'))} MDL</h2></section><section><small>Invoices available</small><h2>{esc(data.get('available_invoices_count', '—'))}</h2></section></div>
        <section><h2>Export CSV</h2><div class="links">{formats}</div><p>Selected format: {"European (semicolon, decimal comma)" if fmt == "eu" else "International (comma, decimal dot)"}</p><p>Last successful sync (UTC): {esc(data.get('last_sync', 'Unknown'))}</p><p>Invoice history: {esc(data.get('bill_history_status', 'Not yet available'))} · {esc(data.get('bill_history_months', '—'))} months · last invoice refresh (UTC): {esc(data.get('bill_history_last_sync', 'Unknown'))}</p><div class="links">{links}</div><p class="note">Downloads use the last valid snapshot, which may be stale. Monthly summary groups invoices by issue month and consumption by billing month; blank cells mean missing or ambiguous data. Advance invoices are included in the invoice export, but excluded from monthly energy totals. No payment transaction history is provided.</p></section>'''
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Premier Energy Moldova</title><style>body{{font:16px system-ui,sans-serif;margin:0;background:#f1f5f9;color:#18334c}}main{{max-width:1000px;margin:auto;padding:24px}}header{{display:flex;justify-content:space-between;align-items:center;gap:12px}}h1{{font-size:26px}}h2{{font-size:22px;margin:8px 0}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px}}section{{background:white;border:1px solid #d8e1e8;border-radius:12px;padding:20px;margin:12px 0}}.links{{display:flex;flex-wrap:wrap;gap:10px}}.button{{background:#214b70;color:white;border-radius:8px;padding:12px;text-decoration:none}}.button[aria-current="true"]{{outline:3px solid #32b985;outline-offset:2px}}.note,small{{color:#52687b}}@media(prefers-color-scheme:dark){{body{{background:#141b24;color:#e2e8f0}}section{{background:#202a36;border-color:#394655}}.note,small{{color:#b7c5d4}}}}</style></head><body><main><header><h1>Premier Energy Moldova</h1><span>v{esc(version)}</span></header><p>Unofficial · Read-only · Local exports</p>{content}</main></body></html>'''.encode('utf-8')


def start_web(get_snapshot, version, *, bind='0.0.0.0', port=8099, allowed='172.30.32.2'):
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
            data = get_snapshot()
            if path == '/':
                self.respond(200, page_html(data, version, fmt), 'text/html; charset=utf-8')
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
