"""Export one native-resolution OMERO region to a calibrated, channel-labelled OME-TIFF.

Run in an environment with omero-py, numpy and tifffile. Use the OMERO.server
address supplied by your facility. Your password is requested in the terminal.
"""
import argparse
import getpass
from pathlib import Path
import os
import tempfile
from contextlib import contextmanager

MAX_REGION_BYTES = 96 * 1024 * 1024
PIXEL_TYPES = {
    'int8': 'i1', 'uint8': 'u1', 'int16': 'i2', 'uint16': 'u2',
    'int32': 'i4', 'uint32': 'u4', 'float': 'f4', 'double': 'f8',
}


@contextmanager
def native_pixels(image):
    pixels = image.getPrimaryPixels()
    store = pixels._prepareRawPixelsStore()
    try:
        levels = store.getResolutionLevels()
        if levels > 1:
            store.setResolutionLevel(levels - 1)
        yield pixels, store, levels
    finally:
        store.close()


def export_region(image, args):
    import numpy as np
    import tifffile

    w, h = args.width, args.height
    if min(args.x, args.y) < 0 or min(w, h) < 1:
        raise ValueError("Choose positive dimensions and a nonnegative origin.")
    if args.x + w > image.getSizeX() or args.y + h > image.getSizeY():
        raise ValueError("The requested region extends beyond this image.")
    if not (1 <= args.z <= image.getSizeZ() and 1 <= args.time <= image.getSizeT()):
        raise ValueError("The requested Z or time point is outside this image.")
    channels = list(range(image.getSizeC())) if args.channel is None else [args.channel - 1]
    if not channels or any(c < 0 or c >= image.getSizeC() for c in channels):
        raise ValueError("The requested channel is outside this image.")
    names = [ch.getLabel() or 'Channel '+str(i+1) for i, ch in enumerate(image.getChannels())]
    meta = {'axes':'CYX','Channel':{'Name':[names[c] for c in channels]},
            'Name':getattr(args, 'label', None) or image.getName() or f'OMERO image {image.getId()}',
            'Description':f'OMERO image {image.getId()}, x={args.x}, y={args.y}, z={args.z}, t={args.time}; native pixels.'}
    for axis, value in [('X',image.getPixelSizeX()),('Y',image.getPixelSizeY())]:
        if value is not None and value > 0:
            meta['PhysicalSize'+axis] = value
            meta['PhysicalSize'+axis+'Unit'] = 'µm'
    output = Path(args.output)
    if output.exists():
        raise ValueError('Choose a new output filename.')
    # Publish the complete file only after every requested channel has arrived.
    with tempfile.NamedTemporaryFile(dir=output.parent,suffix='.ome.tif',delete=False) as f:
        tmp = Path(f.name)
    try:
        with native_pixels(image) as (pixels, store, _):
            kind = PIXEL_TYPES.get(pixels.getPixelsType().value)
            if not kind:
                raise ValueError('This OMERO pixel type is not supported.')
            dtype = np.dtype(kind)
            if w * h * len(channels) * dtype.itemsize > MAX_REGION_BYTES:
                raise ValueError('This selection exceeds the native read limit. Choose a smaller region.')

            def planes():
                chunk = 1024
                for c in channels:
                    print(f'Reading channel {c+1} of {image.getSizeC()}', flush=True)
                    plane = np.empty((h, w), dtype=dtype)
                    for y in range(0, h, chunk):
                        for x in range(0, w, chunk):
                            cw, ch = min(chunk, w-x), min(chunk, h-y)
                            block = store.getTile(args.z-1, c, args.time-1, args.x+x, args.y+y, cw, ch)
                            samples = np.frombuffer(block, dtype=dtype.newbyteorder('>'))
                            plane[y:y+ch, x:x+cw] = samples.reshape(ch, cw)
                    if hasattr(args, 'means'):
                        mean = float(plane.mean(dtype=np.float64))
                        args.means.append(mean if np.isfinite(mean) else None)
                    yield plane

            if w == 1:
                # The inferred TIFF layout drops a singleton X axis. Write one page per channel.
                c = len(channels)
                ome = tifffile.OmeXml()
                ome.addimage(dtype, (c, h, w), (c, 1, 1, h, w, 1), **meta)
                with tifffile.TiffWriter(tmp, ome=False) as writer:
                    for i, plane in enumerate(planes()):
                        description = ome.tostring().encode('utf-8') if i == 0 else None
                        writer.write(plane, photometric='minisblack', metadata=None, description=description)
            else:
                tifffile.imwrite(tmp, planes(), shape=(len(channels), h, w), dtype=dtype,
                                 photometric='minisblack', ome=True, metadata=meta)
        os.link(tmp,output)
    finally:
        tmp.unlink(missing_ok=True)
    return output


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host',required=True,help='OMERO.server host supplied by your facility')
    parser.add_argument('--port',type=int,default=4064)
    parser.add_argument('--user',help='OMERO account name')
    for name in ('image','x','y','width','height'):
        parser.add_argument('--'+name,required=True,type=int)
    parser.add_argument('--z',type=int,default=1,help='Z plane, starting at 1')
    parser.add_argument('--time',type=int,default=1,help='Time point, starting at 1')
    parser.add_argument('--channel',type=int,help='Channel starting at 1. Omit to export every channel.')
    parser.add_argument('--output',required=True,help='New local .ome.tif filename')
    args=parser.parse_args()
    from omero.gateway import BlitzGateway
    with BlitzGateway(args.user or input('OMERO username: '),getpass.getpass('OMERO password: '),
                      host=args.host,port=args.port,secure=True) as conn:
        conn.SERVICE_OPTS.setOmeroGroup('-1')
        image=conn.getObject('Image',args.image)
        if image is None:
            parser.exit(1,'The image is unavailable to this account.\n')
        print('Saved',export_region(image,args))


if __name__=='__main__':
    main()
