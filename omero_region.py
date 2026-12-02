"""Export one native-resolution OMERO region to a calibrated, channel-labelled OME-TIFF.

Run in an environment with omero-py, numpy and tifffile. Use the OMERO.server
address supplied by your facility. Your password is requested in the terminal.
"""
import argparse
import getpass
from pathlib import Path
import os
import tempfile


def export_region(image, args):
    import numpy as np
    import tifffile

    w, h = args.width, args.height
    if min(args.x, args.y) < 0 or not (1 <= w <= 2048 and 1 <= h <= 2048):
        raise ValueError("Choose positive dimensions up to 2048 px and a nonnegative origin.")
    if args.x + w > image.getSizeX() or args.y + h > image.getSizeY():
        raise ValueError("The requested region extends beyond this image.")
    if not (1 <= args.z <= image.getSizeZ() and 1 <= args.time <= image.getSizeT()):
        raise ValueError("The requested Z or time point is outside this image.")
    channels = list(range(image.getSizeC())) if args.channel is None else [args.channel - 1]
    if not channels or any(c < 0 or c >= image.getSizeC() for c in channels):
        raise ValueError("The requested channel is outside this image.")
    pixels = image.getPrimaryPixels()
    region = (args.x, args.y, w, h)
    names = [ch.getLabel() or 'Channel '+str(i+1) for i, ch in enumerate(image.getChannels())]
    requests = [(args.z-1, c, args.time-1, region) for c in channels]
    tiles = iter(pixels.getTiles(requests))
    first = np.asarray(next(tiles))
    def planes():
        from itertools import chain
        for c, tile in zip(channels, chain([first], tiles)):
            plane = np.asarray(tile)
            if plane.shape != (h, w) or plane.dtype != first.dtype:
                raise ValueError("Unexpected tile dimensions or pixel type from OMERO.")
            print(f"Reading channel {c+1} of {image.getSizeC()}", flush=True)
            if hasattr(args, "means"):
                mean=float(plane.mean(dtype=np.float64))
                args.means.append(mean if np.isfinite(mean) else None)
            yield plane
    meta = {'axes':'CYX','Channel':{'Name':[names[c] for c in channels]},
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
        tifffile.imwrite(tmp,planes(),shape=(len(channels),h,w),dtype=first.dtype,
                         photometric='minisblack',ome=True,metadata=meta)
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
