#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Measure thread spools with a webcam and write their colours into a thread list.

    python3 -I thread_capture.py --threads hackspace-threads.json [--port 8765] [--no-open]

Serves a page on http://127.0.0.1:PORT (localhost, so Chrome lets it use the
webcam and speech recognition). In the page:
  - Calibrate with known references (a ColorChecker, a grey card and white
    paper, LEGO bricks…) so the camera's colour response is corrected.
  - Say a spool's number aloud while holding it to the camera ("zero eight
    eight one", or "white"); it is selected and snapped. Or click a row and
    press Space.
Each snap is written into the thread list at once: the corrected colour as
`hex`, the nearest Brother thread, `confidence` (high when calibrated, else
medium), and a `measured` record; the first write of a run backs the list up
to LIST.bak, and a photo of the spool goes in LIST-photos/NO.jpg.

Standard library only. Binds to 127.0.0.1, and every write needs the page's
one-time token, so no other site can write to the list.
"""

import argparse
import base64
import datetime
import http.server
import json
import os
import re
import secrets
import shutil
import sys
import threading
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import zigzag_convert as zc  # noqa: E402  (the Brother chart and CIEDE2000)


def _lin(hx):
    h = hx.lstrip('#')
    return [(c / 12.92) if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
            for c in (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))]


def _hex(lin):
    out = []
    for l in lin:
        l = min(1.0, max(0.0, l))
        out.append(round(255 * (12.92 * l if l <= 0.0031308 else 1.055 * l ** (1 / 2.4) - 0.055)))
    return '#%02x%02x%02x' % tuple(out)


def nearest_brother(hx, n=3):
    """The n nearest Brother threads: [(code, name, hex, deltaE)], nearest first."""
    rows = sorted(((zc.delta_e2000(hx, b[1]), b) for b in zc.BROTHER_THREADS), key=lambda r: r[0])[:n]
    return [{'code': b[0], 'name': b[2], 'hex': b[1], 'deltaE': round(d, 1)} for d, b in rows]


KEEP_SNAPS = 8          # snaps kept per spool
AGREE_DELTA_E = 4.0     # snaps within this of their mean agree


def combine(snaps):
    """Snaps taken under the latest calibration -> (mean hex, spread, count).
    The spread is the furthest snap from the mean (CIEDE2000)."""
    if not snaps:
        return None, 0.0, 0
    sig = snaps[-1].get('cal')
    same = [s for s in snaps if s.get('cal') == sig]
    if len(same) >= 3:
        # One odd snap (the spool not yet in the ring) shouldn't drag the
        # rest: keep those near the median, the median itself at least.
        med = _hex([sorted(_lin(s['hex'])[i] for s in same)[len(same) // 2] for i in range(3)])
        near = [s for s in same if zc.delta_e2000(med, s['hex']) <= 2 * AGREE_DELTA_E]
        same = near or same
    lins = [_lin(s['hex']) for s in same]
    mean = _hex([sum(l[i] for l in lins) / len(lins) for i in range(3)])
    spread = max(zc.delta_e2000(mean, s['hex']) for s in same)
    return mean, round(spread, 1), len(same)


class Store:
    """The thread list on disk: read it, and update one spool at a time."""

    def __init__(self, path):
        self.path = os.path.abspath(path)
        self.photos = os.path.splitext(self.path)[0] + '-photos'
        self.lock = threading.Lock()
        self.backed_up = False
        zc.load_threads(self.path)  # fail early on a bad list

    def read(self):
        with open(self.path, encoding='utf-8') as f:
            return json.load(f)

    def _write(self, data):
        if not self.backed_up:
            shutil.copyfile(self.path, self.path + '.bak')
            self.backed_up = True
        tmp = self.path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write('\n')
        os.replace(tmp, self.path)

    def _spool(self, data, no):
        spool = next((t for t in data['threads'] if str(t.get('no')) == no), None)
        if spool is None:
            raise KeyError(no)
        return spool

    def add_snap(self, no, snap, photo=None):
        """Add one snap to a spool. Every snap is kept (the last KEEP_SNAPS);
        the spool's colour is the mean of those under the latest calibration,
        and it is only `high` when calibrated and two or more snaps agree."""
        with self.lock:
            data = self.read()
            spool = self._spool(data, no)
            m = spool.get('measured')
            if not m or 'snaps' not in m:
                # First measurement: keep what it was before, to compare and
                # to go back to (and drop an old single-snap record).
                before = {k: spool[k] for k in ('hex', 'confidence', 'name', 'brother_nearest', 'basis') if k in spool}
                if m:  # an old single-snap record: its colour was a measurement, not what came before
                    before = {'hex': m['previous']} if m.get('previous') and not spool.get('brother') else {}
                m = spool['measured'] = {'before': before, 'snaps': []}
            m['snaps'] = (m['snaps'] + [snap])[-KEEP_SNAPS:]
            mean, spread, n = combine(m['snaps'])
            near = nearest_brother(mean, 5)
            calibrated = bool(snap.get('cal'))
            for k in ('name', 'basis'):
                spool.pop(k, None)
            if not m.get('chosen'):  # a match the user picked stands; snaps still add to the record
                spool['hex'] = mean
                spool['brother_nearest'] = near[0]['code']
                spool['confidence'] = 'high' if (calibrated and n >= 2 and spread <= AGREE_DELTA_E) else 'medium'
            m.update({'when': snap['when'], 'n': n, 'spread': spread, 'nearestBrother': near,
                      'ambiguous': len(near) > 1 and near[1]['deltaE'] - near[0]['deltaE'] < 2.0})
            self._write(data)
            if photo:
                os.makedirs(self.photos, exist_ok=True)
                safe = re.sub(r'[^A-Za-z0-9_-]', '_', no)
                with open(os.path.join(self.photos, f'{safe}-{len(m["snaps"])}.jpg'), 'wb') as f:
                    f.write(photo)
            return spool

    def choose(self, no, code):
        """The user picked the Brother thread this spool looks like: it is
        the spool's colour now, confirmed by eye (the camera's record stays)."""
        b = zc.BROTHER.get(str(code).zfill(3))
        if b is None:
            raise ValueError(f'Brother {code} is not in the chart')
        with self.lock:
            data = self.read()
            spool = self._spool(data, no)
            m = spool.setdefault('measured', {'before': {}, 'snaps': []})
            m['chosen'] = str(code).zfill(3)
            spool.update({'brother': m['chosen'], 'hex': b[0], 'brother_nearest': m['chosen'], 'confidence': 'high'})
            for k in ('name', 'basis'):
                spool.pop(k, None)
            self._write(data)
            return spool


def make_handler(store, token, page):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            sys.stderr.write('  ' + (fmt % args) + '\n')

        def _host_ok(self):
            host = (self.headers.get('Host') or '').split(':')[0]
            return host in ('127.0.0.1', 'localhost')  # (DNS rebinding)

        def _send(self, code, body, ctype='application/json'):
            data = body if isinstance(body, bytes) else json.dumps(body).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', ctype + ('; charset=utf-8' if ctype.startswith(('text', 'application/json')) else ''))
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, {'error': 'Open this page as http://127.0.0.1 or http://localhost.'})
            if self.path in ('/', '/index.html'):
                return self._send(200, page.replace('__TOKEN__', token).encode('utf-8'), 'text/html')
            if self.path == '/api/data':
                return self._send(200, {
                    'list': os.path.basename(store.path),
                    'data': store.read(),
                    'brother': [{'code': c, 'hex': h, 'name': n} for c, h, n in zc.BROTHER_THREADS],
                })
            return self._send(404, {'error': 'not found'})

        def do_POST(self):
            if not self._host_ok() or self.headers.get('X-Token') != token:
                return self._send(403, {'error': 'This page is not the one the tool served (reload it).'})
            if self.path not in ('/api/measure', '/api/choose'):
                return self._send(404, {'error': 'not found'})
            try:
                n = int(self.headers.get('Content-Length') or 0)
                if n > 2_000_000:
                    return self._send(413, {'error': 'too large'})
                body = json.loads(self.rfile.read(n))
                no = str(body['no'])
                if self.path == '/api/choose':
                    return self._send(200, {'ok': True, 'spool': store.choose(no, body['brother'])})
                hx = zc.hex_colour(body['hex'])
                if not hx:
                    raise ValueError('hex')
                photo = None
                m = re.fullmatch(r'data:image/jpeg;base64,([A-Za-z0-9+/=]+)', body.get('photo') or '')
                if m:
                    photo = base64.b64decode(m.group(1))
                cal = body.get('calibration') or {}
                snap = {
                    'hex': hx,
                    'raw': zc.hex_colour(body.get('raw')),
                    'white': zc.hex_colour(body.get('white')),
                    'when': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                    # Snaps are only averaged with others under the same calibration.
                    'cal': (f'{cal.get("kind")}/{cal.get("refs")}/{cal.get("id")}' if cal.get('refs') else ''),
                    'flags': [f for f in body.get('flags') or [] if isinstance(f, str)][:4],
                }
                spool = store.add_snap(no, snap, photo)
                return self._send(200, {'ok': True, 'spool': spool})
            except KeyError:
                return self._send(404, {'error': f'No spool {body.get("no")!r} in the list.'})
            except (ValueError, TypeError, json.JSONDecodeError) as e:
                return self._send(400, {'error': f'Bad request: {e}'})

    return Handler


def main(argv=None):
    ap = argparse.ArgumentParser(description='Measure thread spools with a webcam into a thread list.')
    ap.add_argument('--threads', required=True, help='the thread list (JSON) to fill in')
    ap.add_argument('--port', type=int, default=8765)
    ap.add_argument('--no-open', action='store_true', help="don't open the page in the browser")
    args = ap.parse_args(argv)
    try:
        store = Store(args.threads)
    except (OSError, zc.ConvertError, ValueError) as e:
        print(json.dumps({'ok': False, 'error': str(e)}))
        return 1
    with open(os.path.join(HERE, 'thread_capture.html'), encoding='utf-8') as f:
        page = f.read()
    token = secrets.token_urlsafe(18)
    server = http.server.ThreadingHTTPServer(('127.0.0.1', args.port), make_handler(store, token, page))
    url = f'http://127.0.0.1:{args.port}/'
    print(json.dumps({'ok': True, 'url': url, 'threads': store.path,
                      'note': 'Open it in Chrome (webcam and speech). Ctrl+C stops it.'}), flush=True)
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
