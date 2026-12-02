"""Connect MPsStudio to OMERO from a Python environment with omero-py, numpy and tifffile.
Example: python omero_workspace.py --web-host images.example.org --public-workspace
"""
import argparse
import getpass
from html import escape
import json
import secrets
import tempfile
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.request import urlopen
from omero_region import export_region


def discover_servers(web_host, web_prefix):
    url = f'https://{web_host}{web_prefix}/api/v0/servers/'
    with urlopen(url, timeout=10) as response:
        servers = json.load(response)['data']
    return [(server['host'], int(server['port'])) for server in servers if server.get('host')]


def pairing_page(public_origin, web_host, token, nonce):
    message = json.dumps({'type': 'mps-omero-pair', 'host': web_host, 'token': token}).replace('<', '\\u003c')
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


def main():
    from omero.gateway import BlitzGateway
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', help='OMERO client host, if the web server does not list it')
    parser.add_argument('--web-host', required=True)
    parser.add_argument('--web-prefix', default='', help='Optional path before /webclient/ on the OMERO site')
    parser.add_argument('--port', type=int, help='Override the OMERO client port')
    parser.add_argument('--public-workspace', action='store_true', help='Pair the public MPsStudio tab with this local session')
    args = parser.parse_args()
    web = urlsplit('https://'+args.web_host)
    if not web.hostname or web.username or web.password or web.path or web.query or web.fragment:
        parser.error('--web-host must be a hostname, optionally with a port')
    args.web_host = web.netloc.lower()
    prefix = urlsplit(args.web_prefix)
    if prefix.scheme or prefix.netloc or prefix.query or prefix.fragment or (prefix.path and not prefix.path.startswith('/')):
        parser.error('--web-prefix must be a path starting with /')
    web_prefix = prefix.path.rstrip('/')
    if args.host:
        client_host, client_port = args.host, args.port or 4064
    else:
        try:
            servers = discover_servers(args.web_host, web_prefix)
        except (OSError, ValueError, KeyError, TypeError):
            servers = []
        if not servers:
            parser.error('The web server did not list a client address. Ask your OMERO administrator and supply it with --host.')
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
    public_origin = 'https://sctwissell.github.io'
    token = secrets.token_urlsafe(24)
    folder = Path(__file__).resolve().parent
    app = None if args.public_workspace else (folder / json.loads((folder/'latest.json').read_text())['file']).read_bytes()
    print(f'Signing in to OMERO at {client_host}:{client_port}', flush=True)
    with BlitzGateway(input('OMERO username: '), getpass.getpass('OMERO password: '),
                      host=client_host, port=client_port, secure=True) as conn:
        conn.SERVICE_OPTS.setOmeroGroup('-1')

        class Handler(BaseHTTPRequestHandler):
            def answer(self, status, mime, body, source=None, nonce=None):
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
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.headers.get('Host') == address:
                    if args.public_workspace and self.path == '/pair':
                        nonce = secrets.token_urlsafe(16)
                        return self.answer(200, 'text/html; charset=utf-8',
                                           pairing_page(public_origin, args.web_host, token, nonce), nonce=nonce)
                    if self.path == '/' and app is not None:
                        return self.answer(200, 'text/html; charset=utf-8', app)
                self.send_error(404)

            def do_OPTIONS(self):
                if not (args.public_workspace and self.path == '/omero-region' and
                        self.headers.get('Host') == address and self.headers.get('Origin') == public_origin):
                    return self.send_error(403)
                self.answer(204, 'text/plain', b'')

            def do_POST(self):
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
                    if req['host'] != args.web_host:
                        raise ValueError('This link belongs to a different OMERO server.')
                    if 'plate' in req:
                        plate = conn.getObject('Plate', int(req['plate']))
                        if plate is None:
                            raise ValueError('Plate unavailable to this account.')
                        wells = [{'id':w.getId(),'row':w.row,'col':w.column,
                                 'label':w.getWellPos(),'count':w.countWellSample()} for w in plate.listChildren()]
                        def extent(value, axis):
                            return max(value.val if value else 0, max((w[axis]+1 for w in wells), default=0))
                        data = {'rows':extent(plate._obj.getRows(),'row'),'cols':extent(plate._obj.getColumns(),'col'),'wells':wells}
                        return self.answer(200,'application/json',json.dumps(data).encode())
                    if 'well' in req:
                        well = conn.getObject('Well',int(req['well']))
                        if well is None:
                            raise ValueError('Well unavailable to this account.')
                        fields=[]
                        for index in range(well.countWellSample()):
                            image=well.getImage(index)
                            if image:
                                fields.append([image.getId(),f'Field {index+1} · {image.getName()}'])
                        return self.answer(200,'application/json',json.dumps(fields).encode())
                    image = conn.getObject('Image',int(req['image']))
                    if image is None:
                        raise ValueError('Image unavailable to this account.')
                    w,h = min(512,image.getSizeX()),min(512,image.getSizeY())
                    def origin(axis, size, extent):
                        center = req.get(axis)
                        return max(0,min(size-extent,round(center if center is not None else size/2)-extent//2))
                    with tempfile.TemporaryDirectory() as tmp:
                        region = SimpleNamespace(x=origin('x',image.getSizeX(),w),y=origin('y',image.getSizeY(),h),width=w,height=h,z=int(req['z'])+1,time=int(req['t'])+1,channel=None,output=tmp+'/region.ome.tif')
                        region.means=[]
                        body = export_region(image,region).read_bytes()
                    self.answer(200,'image/tiff',body,{'x':region.x,'y':region.y,'w':w,'h':h,'means':region.means})
                except Exception as error:
                    self.answer(400,'text/plain',str(error).encode()[:500])

        with HTTPServer(('127.0.0.1',18732 if args.public_workspace else 0),Handler) as server:
            address = '127.0.0.1:'+str(server.server_port)
            print('Connector running. Press Ctrl+C to close.')
            if args.public_workspace:
                print('Enter this pairing code in MPsStudio:',token)
            else:
                webbrowser.open('http://'+address+'/')
            server.serve_forever()


if __name__=='__main__':
    main()
