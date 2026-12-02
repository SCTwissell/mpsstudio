"""Run beside MPsStudio's HTML and omero_region.py in an OMERO Python environment.
Example: python omero_workspace.py --host OMERO_SERVER --web-host omeroplus.sanger.ac.uk
"""
import argparse
import getpass
import json
import tempfile
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from omero_region import export_region


def main():
    from omero.gateway import BlitzGateway
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', required=True)
    parser.add_argument('--web-host', required=True)
    parser.add_argument('--port', type=int, default=4064)
    args = parser.parse_args()
    folder = Path(__file__).resolve().parent
    app = (folder / json.loads((folder/'latest.json').read_text())['file']).read_bytes()
    with BlitzGateway(input('OMERO username: '), getpass.getpass('OMERO password: '),
                      host=args.host, port=args.port, secure=True) as conn:
        conn.SERVICE_OPTS.setOmeroGroup('-1')

        class Handler(BaseHTTPRequestHandler):
            def answer(self, status, mime, body):
                self.send_response(status)
                self.send_header('Content-Type', mime)
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.headers.get('Host') != address or self.path != '/':
                    return self.send_error(404)
                self.answer(200, 'text/html; charset=utf-8', app)

            def do_POST(self):
                if self.path != '/omero-region' or self.headers.get('Host') != address or self.headers.get('Origin') != 'http://'+address:
                    return self.send_error(403)
                try:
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
                        fields = []
                        for well in plate.listChildren():
                            for index in range(well.countWellSample()):
                                image = well.getImage(index)
                                if image:
                                    fields.append([image.getId(), f'{well.getWellPos()} · Field {index+1}'])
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
                        body = export_region(image,region).read_bytes()
                    self.answer(200,'image/tiff',body)
                except Exception as error:
                    self.answer(400,'text/plain',str(error).encode()[:500])

        with HTTPServer(('127.0.0.1',0),Handler) as server:
            address = '127.0.0.1:'+str(server.server_port)
            print('Open http://'+address+' . Press Ctrl+C to close.')
            webbrowser.open('http://'+address+'/')
            server.serve_forever()


if __name__=='__main__':
    main()
