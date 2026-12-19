"""Connect MPsStudio to OMERO from a Python environment with omero-py, numpy and tifffile.
Example: python omero_workspace.py --web-host images.example.org --public-workspace
"""
import argparse
import getpass
from html import escape
from io import BytesIO
import json
import secrets
import shutil
import tempfile
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.request import urlopen
from omero_region import MAX_REGION_BYTES, PIXEL_TYPES, export_region, native_pixels


def discover_servers(web_host, web_prefix):
    url = f'https://{web_host}{web_prefix}/api/v0/servers/'
    with urlopen(url, timeout=10) as response:
        servers = json.load(response)['data']
    return [(server['host'], int(server['port'])) for server in servers if server.get('host')]


def pairing_page(public_origin, web_host, web_prefix, token, nonce):
    message = json.dumps({'type': 'mps-omero-pair', 'host': web_host, 'prefix': web_prefix,
                          'token': token, 'api': 2}).replace('<', '\\u003c')
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pair OMERO with MPsStudio</title>
<style>html{{color-scheme:light dark}}body{{font:16px/1.5 system-ui;margin:28px}}button{{font:inherit;padding:8px 14px}}</style>
<h1>Pair OMERO with MPsStudio</h1>
<p>Allow MPsStudio to read images available to this OMERO session on {escape(web_host)}.</p>
<button type="button" id="pair">Allow MPsStudio</button><p id="status" role="status"></p>
<script nonce="{nonce}">
const pair = document.getElementById('pair');
const status = document.getElementById('status');
if (!window.opener) {{
  pair.hidden = true;
  status.textContent = 'Open this window from the OMERO panel in MPsStudio.';
}}
pair.onclick = () => {{
  window.opener.postMessage({message}, {json.dumps(public_origin)});
  window.close();
}};
</script></html>""".encode()


def image_details(image):
    with native_pixels(image) as (pixels, store, levels):
        kind = PIXEL_TYPES.get(pixels.getPixelsType().value)
        if kind is None:
            raise ValueError('This OMERO pixel type is not supported.')
        tw, th = store.getTileSize() if levels > 1 else (0, 0)
    width, height = image.getSizeX(), image.getSizeY()
    grid = {'width': tw, 'height': th} if tw > 0 and th > 0 and (tw < width or th < height) else None
    return {'id': image.getId(), 'name': image.getName(), 'width': width, 'height': height,
            'channels': [ch.getLabel() or f'Channel {i+1}' for i, ch in enumerate(image.getChannels())],
            'z': image.getSizeZ(), 't': image.getSizeT(), 'kind': kind, 'tile': grid,
            'umX': image.getPixelSizeX(), 'umY': image.getPixelSizeY(),
            'byteLimit': MAX_REGION_BYTES}


class ConnectorServer(HTTPServer):
    allow_reuse_address = True


def channel_preview(image, channel, z, t):
    """Render one channel across the whole field without changing OMERO settings."""
    import numpy as np
    from PIL import Image

    if not 0 <= channel < image.getSizeC():
        raise ValueError('Choose a channel available in this image.')
    with native_pixels(image) as (pixels, store, levels):
        dtype = np.dtype(PIXEL_TYPES[pixels.getPixelsType().value]).newbyteorder('>')
        width, height = image.getSizeX(), image.getSizeY()
        if levels > 1:
            sizes = sorted(((r.sizeX, r.sizeY) for r in store.getResolutionDescriptions()),
                           key=lambda size: size[0] * size[1])
            level = next((i for i, size in enumerate(sizes) if max(size) >= 1024), len(sizes) - 1)
            store.setResolutionLevel(level)
            width, height = sizes[level]
        scale = min(1, 1024 / max(width, height))
        w, h = max(1, round(width * scale)), max(1, round(height * scale))
        x = (np.arange(w, dtype=np.int64) * 2 + 1) * width // (2 * w)
        y = (np.arange(h, dtype=np.int64) * 2 + 1) * height // (2 * h)
        samples = np.empty((h, w), dtype=np.float32)
        block = 512
        for by in np.unique(y // block):
            y0 = int(by) * block
            yi = np.flatnonzero(y // block == by)
            for bx in np.unique(x // block):
                x0 = int(bx) * block
                xi = np.flatnonzero(x // block == bx)
                bw, bh = min(block, width - x0), min(block, height - y0)
                raw = store.getTile(z, channel, t, x0, y0, bw, bh)
                tile = np.frombuffer(raw, dtype=dtype).reshape(bh, bw)
                samples[np.ix_(yi, xi)] = tile[np.ix_(y[yi] - y0, x[xi] - x0)]

    finite = np.isfinite(samples)
    rendered = np.zeros(samples.shape, dtype=np.uint8)
    if finite.any():
        values = samples[finite]
        lo, hi = np.percentile(values, [1, 99.8])
        if hi <= lo:
            hi = float(values.max())
        if hi > lo:
            rendered[finite] = np.clip((values.astype(np.float64) - lo) * (255 / (hi - lo)), 0, 255)
    output = BytesIO()
    Image.fromarray(rendered).save(output, format='JPEG', quality=88)
    return output.getvalue()


def main():
    from omero.gateway import BlitzGateway
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', help='OMERO client host, if the web server does not list it')
    parser.add_argument('--web-host', required=True)
    parser.add_argument('--web-prefix', default='', help='Optional path before /webclient/ on the OMERO site')
    parser.add_argument('--port', type=int, help='Override the OMERO client port')
    parser.add_argument('--user', help='OMERO username; the password is entered in Terminal')
    parser.add_argument('--public-workspace', action='store_true', help='Pair the public MPsStudio tab with this local session')
    parser.add_argument('--local-workspace', action='store_true', help='Pair the local MPsStudio preview')
    args = parser.parse_args()
    if args.local_workspace and args.public_workspace:
        parser.error('Choose one workspace to pair.')
    if args.local_workspace:
        args.public_workspace = True
    web = urlsplit('https://'+args.web_host)
    if not web.hostname or web.username or web.password or web.path or web.query or web.fragment:
        parser.error('--web-host must be a hostname, optionally with a port')
    args.web_host = web.netloc.lower()
    prefix = urlsplit(args.web_prefix)
    if prefix.scheme or prefix.netloc or prefix.query or prefix.fragment or (prefix.path and not prefix.path.startswith('/')):
        parser.error('--web-prefix must be a path starting with /')
    web_prefix = prefix.path.rstrip('/')
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error('Use an OMERO client port from 1 to 65535.')
    if args.host and not all(c.isalnum() or c in '.-:' for c in args.host):
        parser.error('Use the OMERO client hostname supplied by your facility, without a protocol or path.')
    if args.host:
        client_host, client_port = args.host, args.port or 4064
    else:
        try:
            servers = discover_servers(args.web_host, web_prefix)
        except (OSError, ValueError, KeyError, TypeError):
            servers = []
        if not servers:
            parser.error('The web server did not list a client address. Enter the OMERO server hostname from your imaging facility in Connector setup and copy the command again.')
        if len(servers) > 1:
            for index, (host, port) in enumerate(servers, 1):
                print(f'{index}. {host}:{port}')
            try:
                choice = int(input('Choose an OMERO server number: '))
            except ValueError:
                choice = 0
            if not 1 <= choice <= len(servers):
                parser.error('Choose a server number from the list.')
            client_host, client_port = servers[choice-1]
        else:
            client_host, client_port = servers[0]
        client_port = args.port or client_port
    public_origin = 'http://127.0.0.1:8765' if args.local_workspace else 'https://sctwissell.github.io'
    token = secrets.token_urlsafe(24)
    folder = Path(__file__).resolve().parent
    app = None if args.public_workspace else (folder / json.loads((folder/'latest.json').read_text())['file']).read_bytes()
    try:
        server = ConnectorServer(('127.0.0.1', 18732 if args.public_workspace else 0), BaseHTTPRequestHandler)
    except OSError as error:
        parser.exit(1, f'Cannot open the local connector ({error.strerror}). If an earlier connector is running, stop it with Ctrl+C in its Terminal window and retry.\n')
    address = '127.0.0.1:'+str(server.server_port)
    print(f'Signing in to OMERO at {client_host}:{client_port}', flush=True)
    user, secret = args.user or input('OMERO username: ').strip(), getpass.getpass('OMERO password: ')

    def sign_in():
        # v175: kept in this Terminal process so the connector can sign in again when OMERO ends an idle session.
        return BlitzGateway(user, secret, host=client_host, port=client_port, secure=True)
    conn = sign_in()
    with server:
        if not conn.connect():
            conn.close()
            parser.exit(1, 'Could not sign in. Check your OMERO account and server address. Connect to your facility’s network or VPN if it is required.\n')
        try:
            serve(args, conn, server, address, public_origin, web_prefix, token, app, sign_in)
        finally:
            conn.close()


def serve(args, conn, server, address, public_origin, web_prefix, token, app, sign_in=None):
    try:
        conn.SERVICE_OPTS.setOmeroGroup('-1')

        def ensure_session():
            # v175: OMERO ends idle sessions; sign in again instead of failing with Ice.ConnectionLostException.
            nonlocal conn
            try:
                if conn.keepAlive():
                    return
            except Exception:
                pass
            fresh = sign_in() if sign_in else None
            try:
                ok = fresh is not None and fresh.connect()
            except Exception:
                ok = False
            if not ok:
                raise ValueError('The OMERO session ended and could not be renewed. Press Ctrl+C in the OMERO Terminal '
                                 'window, run the setup command again and sign in.')
            fresh.SERVICE_OPTS.setOmeroGroup('-1')
            old, conn = conn, fresh
            try:
                old.close()
            except Exception:
                pass
            print('OMERO session renewed.', flush=True)

        class Handler(BaseHTTPRequestHandler):
            def answer(self, status, mime, body, source=None, nonce=None, size=None, channel=None):
                self.send_response(status)
                if args.public_workspace and self.headers.get('Origin') == public_origin:
                    self.send_header('Access-Control-Allow-Origin', public_origin)
                    self.send_header('Access-Control-Allow-Methods', 'POST')
                    self.send_header('Access-Control-Allow-Headers', 'Authorization, Content-Type')
                    self.send_header('Access-Control-Allow-Private-Network', 'true')
                self.send_header('Content-Type', mime)
                if nonce:
                    self.send_header('Content-Security-Policy', f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
                    self.send_header('Referrer-Policy', 'no-referrer')
                if source:
                    self.send_header('X-OMERO-Region',json.dumps(source))
                    self.send_header('Access-Control-Expose-Headers','X-OMERO-Region')
                if channel is not None:
                    self.send_header('X-OMERO-Preview-Channel', str(channel))
                    self.send_header('Access-Control-Expose-Headers','X-OMERO-Preview-Channel')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(body) if size is None else size))
                self.end_headers()
                if size is None:
                    self.wfile.write(body)
                else:
                    shutil.copyfileobj(body, self.wfile, length=1024*1024)

            def send_json(self, data):
                return self.answer(200, 'application/json', json.dumps(data, allow_nan=False).encode())

            def do_GET(self):
                if self.headers.get('Host') == address:
                    if args.public_workspace and self.path == '/pair':
                        nonce = secrets.token_urlsafe(16)
                        return self.answer(200, 'text/html; charset=utf-8',
                                           pairing_page(public_origin, args.web_host, web_prefix, token, nonce), nonce=nonce)
                    if self.path == '/' and app is not None:
                        return self.answer(200, 'text/html; charset=utf-8', app)
                self.send_error(404)

            def do_OPTIONS(self):
                if not (args.public_workspace and self.path in ('/omero-region', '/omero-pair') and
                        self.headers.get('Host') == address and self.headers.get('Origin') == public_origin):
                    return self.send_error(403)
                self.answer(204, 'text/plain', b'')

            def do_POST(self):
                if (self.path == '/omero-pair' and args.public_workspace and self.headers.get('Host') == address and
                        self.headers.get('Origin') == public_origin):
                    # v176: MPsStudio pairs by itself; only the MPsStudio site (CORS) can read this reply.
                    return self.send_json({'type': 'mps-omero-pair', 'host': args.web_host, 'prefix': web_prefix,
                                           'token': token, 'api': 2})
                if self.path != '/omero-region' or self.headers.get('Host') != address:
                    return self.send_error(403)
                try:
                    if args.public_workspace:
                        if self.headers.get('Origin') != public_origin or not secrets.compare_digest(
                                self.headers.get('Authorization', ''), 'Bearer '+token):
                            return self.answer(403,'text/plain',b'Enter the current pairing code.')
                    elif self.headers.get('Origin') != 'http://'+address:
                        return self.send_error(403)
                    length = int(self.headers.get('Content-Length', 0))
                    if not 0 < length < 4096:
                        raise ValueError('Invalid request size.')
                    req = json.loads(self.rfile.read(length))
                    ensure_session()
                    if req['host'] != args.web_host:
                        raise ValueError('This link belongs to a different OMERO server.')
                    current = req.get('api') == 2
                    if current and req.get('prefix', '') != web_prefix:
                        raise ValueError('This link belongs to a different OMERO site. Copy the setup command for this link.')
                    if 'plate' in req:
                        plate = conn.getObject('Plate', int(req['plate']))
                        if plate is None:
                            raise ValueError('Plate unavailable to this account.')
                        wells = [{'id':w.getId(),'row':w.row,'col':w.column,
                                 'label':w.getWellPos(),'count':w.countWellSample()} for w in plate.listChildren()]
                        def extent(value, axis):
                            return max(value.val if value else 0, max((w[axis]+1 for w in wells), default=0))
                        data = {'rows':extent(plate._obj.getRows(),'row'),'cols':extent(plate._obj.getColumns(),'col'),'wells':wells}
                        return self.send_json(data)
                    if 'well' in req:
                        well = conn.getObject('Well',int(req['well']))
                        if well is None:
                            raise ValueError('Well unavailable to this account.')
                        fields=[]
                        for index in range(well.countWellSample()):
                            image=well.getImage(index)
                            if image:
                                title = f'Field {index+1} · {image.getName()}'
                                if current:
                                    fields.append({'id': image.getId(), 'index': index+1, 'name': image.getName(),
                                                   'width': image.getSizeX(), 'height': image.getSizeY()})
                                else:
                                    fields.append([image.getId(), title])
                        return self.send_json(fields)
                    image = conn.getObject('Image',int(req['image']))
                    if image is None:
                        raise ValueError('Image unavailable to this account.')
                    if current and req.get('action') == 'describe':
                        return self.send_json(image_details(image))
                    z, t = int(req.get('z', 0)), int(req.get('t', 0))
                    if not (0 <= z < image.getSizeZ() and 0 <= t < image.getSizeT()):
                        raise ValueError('Choose a Z plane and time point available in this image.')
                    if current and req.get('action') == 'preview':
                        if 'channel' in req:
                            channel = req['channel']
                            if type(channel) is not int:
                                raise ValueError('Choose a valid preview channel.')
                            return self.answer(200, 'image/jpeg', channel_preview(image, channel, z, t),
                                               channel=channel)
                        jpg = image.getThumbnail(size=1024, z=z if image.getSizeZ()>1 else None,
                                                 t=t if image.getSizeT()>1 else None, direct=False)
                        if not jpg:
                            raise ValueError('OMERO could not render a full-field preview.')
                        return self.answer(200, 'image/jpeg', jpg)
                    if current:
                        if req.get('action') != 'read':
                            raise ValueError('Choose an image operation.')
                        x, y, w, h = (int(req['region'][key]) for key in ('x','y','w','h'))
                    else:
                        w, h = min(512, image.getSizeX()), min(512, image.getSizeY())
                        def origin(axis, size, extent):
                            center = req.get(axis)
                            return max(0, min(size-extent, round(center if center is not None else size/2)-extent//2))
                        x, y = origin('x', image.getSizeX(), w), origin('y', image.getSizeY(), h)
                    with tempfile.TemporaryDirectory() as tmp:
                        region = SimpleNamespace(x=x, y=y, width=w, height=h, z=z+1, time=t+1,
                                                 channel=None, output=tmp+'/region.ome.tif', means=[],
                                                 label=str(req.get('label', ''))[:160])
                        output = export_region(image, region)
                        with output.open('rb') as body:
                            return self.answer(200, 'image/tiff', body, {'x': x, 'y': y, 'w': w, 'h': h,
                                              'means': region.means}, size=output.stat().st_size)
                except (BrokenPipeError, ConnectionResetError):
                    return
                except Exception as error:
                    self.answer(400,'text/plain',str(error).encode()[:500])

        server.RequestHandlerClass = Handler
        print('Connector running. Return to MPsStudio and select Pair connector. Press Ctrl+C here to close.')
        if args.public_workspace:
            print('Manual pairing code:', token)
        else:
            webbrowser.open('http://'+address+'/')
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nConnector closed.')


if __name__=='__main__':
    main()
