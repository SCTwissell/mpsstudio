#!/usr/bin/env python3
"""MPsStudio v136: build an overview pack for one field inside a Farm22 session task.

Called by the session job like the analysis engine: <tiff> --output <folder> [--companion <ome>] plus engine
arguments it ignores. Reads the original TIFF (the task input is a link to it) and writes
<output>/<file name>.mpsov with the overview code MPsStudio already ships (v136-overview-lib.py).
"""
import argparse
import importlib.util
import os
from pathlib import Path

import numpy as np

spec = importlib.util.spec_from_file_location("mps_overview", Path(__file__).with_name("v136-overview-lib.py"))
lib = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lib)


INDEX_JS = '// Parse only the ND2 index and metadata. The Farm22 worker reads pixel planes.\nconst fs=require(\'node:fs\');\nconst fail=s=>{throw Error(s)},valid=(s,min=1,max=1e9)=>Number.isSafeInteger(s)&&s>=min&&s<=max;\nconst sizeOf=k=>({u1:1,u2:2,u4:4,f4:4,f8:8})[k]||fail(\'Unsupported pixel type\');\nfunction range(file,at,n,limit=96*1024*1024){\n  if(!valid(at,0,file.size)||!valid(n,0,limit)||at+n>file.size)fail(\'Invalid block\');\n  const out=new Uint8Array(n);\n  if(fs.readSync(file.fd,out,0,n,at)!==n)fail(\'Truncated block\');\n  return out;\n}\n// Same verified axis and channel rules as the v222 browser reader.\n  async function nd2(file,options={}){\n    const text=new TextDecoder(), wide=new TextDecoder(\'utf-16le\'), u=(d,i)=>Number(d.getBigUint64(i,true)), d2=a=>new DataView(a.buffer,a.byteOffset,a.byteLength), magic=0x0ABECEDA;\n    if(file.size<64||d2(await range(file,0,4)).getUint32(0,true)!==magic)fail(\'Legacy JPEG-2000 ND2 is not supported by the browser converter. The original has not been changed.\');\n    const sig=\'ND2 CHUNK MAP SIGNATURE 0000001!\', tail=await range(file,file.size-40,40);\n    if(text.decode(tail.subarray(0,32))!==sig)fail(\'ND2 has no complete chunk index. Check that the acquisition finished saving.\');\n    const map=new Map();\n    async function block(off){\n      const d=d2(await range(file,off,16)), n=d.getUint32(4,true), q=u(d,8);\n      if(d.getUint32(0,true)!==magic||!valid(n,0,1e7)||!valid(q,0,file.size)||off+16+n+q>file.size)fail(\'Invalid ND2 chunk header.\');\n      return {at:off+16+n,len:q};\n    }\n    async function body(off,lim){const b=await block(off);return range(file,b.at,b.len,lim);}\n    const table=await body(u(d2(tail),32),32*1024*1024), D=d2(table);\n    for(let j=0;j<table.length;){\n      const e=table.indexOf(33,j);if(e<0||e-j>1024)break;\n      const n=text.decode(table.subarray(j,e+1));if(n===sig)break;\n      if(e+17>table.length)fail(\'Truncated ND2 chunk index.\');\n      map.set(n,u(D,e+1));j=e+17;\n    }\n    function lv(a,p,end,level=0,count=-1){\n      const D=d2(a), o=Object.create(null);\n      if(level>25)fail(\'ND2 metadata is nested too deeply.\');\n      for(let n=0;p+2<end&&(count<0||n<count);n++){\n        const start=p,t=a[p++], nl=a[p++];if(!t||!nl||p+nl*2>end)break;\n        const key=wide.decode(a.subarray(p,p+nl*2)).replace(/\\0.*$/s,\'\');p+=nl*2;let v;\n        switch(t){\n          case 1:v=!!a[p++];break;\n          case 2:v=D.getInt32(p,true);p+=4;break;\n          case 3:v=D.getUint32(p,true);p+=4;break;\n          case 4:v=Number(D.getBigInt64(p,true));p+=8;break;\n          case 5:case 7:v=u(D,p);p+=8;break;\n          case 6:v=D.getFloat64(p,true);p+=8;break;\n          case 8:{let q=p;while(q+1<end&&(a[q]||a[q+1]))q+=2;v=wide.decode(a.subarray(p,q));p=q+2;break;}\n          case 9:{const n=u(D,p);p+=8;if(!valid(n,0,end-p))fail(\'Invalid ND2 metadata length.\');\n            v=a.slice(p,p+n);p+=n;break;}\n          case 11:{const c=D.getUint32(p,true),l=u(D,p+4), stop=start+l;p+=12;if(!valid(l,1,end-start)||stop<p||c>50000)fail(\'Invalid ND2 metadata list.\');v=lv(a,p,stop,level+1,c);p=stop+c*8;break;}\n          default:return o;\n        }\n        if(p>end)fail(\'Truncated ND2 metadata.\');\n        let name=key,i=1;while(name in o)name=key+\'_\'+i++;o[name]=v;\n      }\n      return o;\n    }\n    async function meta(name){\n      if(map.has(name+\'LV!\')){const a=await body(map.get(name+\'LV!\'),24*1024*1024);return lv(a,0,a.length);}\n      return null;\n    }\n    // Some sequence metadata names use the index after "LV".\n    async function seqMeta(base){\n      const i=map.get(base+\'LV|0!\');if(i===undefined)return {};\n      const a=await body(i,24*1024*1024);return lv(a,0,a.length);\n    }\n    const att=await meta(\'ImageAttributes\');if(!att)fail(\'This ND2 metadata variant is not supported in the Farm22 reader.\');\n    const A=att.SLxImageAttributes||att, W=A.uiWidth,H=A.uiHeight,C=A.uiComp||1, width=A.uiWidthBytes||W*C*(A.uiBpcInMemory||16)/8;\n    const bits=A.uiBpcInMemory||16, kind=(A.ePixelType===2?\'f\':\'u\')+bits/8, b=sizeOf(kind), expected=width*H;\n    if(![W,H,C,width].every(v=>valid(v))||C>64||width<W*C*b||!Number.isSafeInteger(expected))fail(\'Invalid ND2 dimensions.\');\n    if(A.eCompression===1)fail(\'Lossy ND2 compression is not yet supported.\');\n    const allFrames=[...map.keys()].filter(k=>/^ImageDataSeq\\|\\d+!$/.test(k)), n=A.uiSequenceCount||allFrames.length;\n    if(!valid(n,1,300000)||n!==allFrames.length)fail(\'The ND2 frame count does not match its index.\');\n    const ex=await meta(\'ImageMetadata\'), P=(await seqMeta(\'ImageMetadataSeq\')), PM=P.SLxPictureMetadata||P, CC=(await seqMeta(\'ImageCalibration\')), CAL=CC.SLxCalibration||CC;\n    let um=Number(PM.dCalibration||CAL.dCalibration)||null, aspect=Number(CAL.dAspect)||1; if(um<=0)um=null;\n    const loops=[];let exn=ex?.SLxExperiment||ex, guard=0, layoutInvalid=false, confirmedZOverride=false;\n    function nearestLoop(child){\n      if(!child||typeof child!==\'object\'||child instanceof Uint8Array)return null;\n      const q=[child];let i=0;while(i<q.length&&i<64){\n        const x=q[i++];if(\'eType\' in x&&\'uLoopPars\' in x)return x;\n        for(const a of Object.values(x))if(a&&typeof a===\'object\'&&!(a instanceof Uint8Array))q.push(a);\n      }return null;\n    }\n    for(;exn&&guard++<15;){\n      const ep=exn.uLoopPars||{}, typ=+exn.eType, child=exn.ppNextLevelEx||ep.ppNextLevelEx;\n      let count=Number(ep.uiCount)||0;\n      if(typ===2&&ep.pItemValid instanceof Uint8Array&&ep.pItemValid.length===count){const good=Array.from(ep.pItemValid).filter(x=>x===1).length;if(good&&Array.from(ep.pItemValid).every(x=>x===0||x===1))count=good;}\n      if(typ===8){const periods=Object.values(ep.pPeriod||{}).filter(x=>x&&typeof x===\'object\');const n=periods.reduce((a,p)=>a+(Number(p.uiCount)||0),0);if(n)count=n;}\n      if(count>1){const k=typ===2?\'p\':typ===4?\'z\':typ===1||typ===8?\'t\':\'\';if(!k||loops.some(l=>l.k===k)){layoutInvalid=true;break;}loops.push({k,n:count,ep,type:typ});}\n      const next=nearestLoop(child);if(!next||next===exn)break;exn=next;\n    }\n    if(layoutInvalid||loops.reduce((p,l)=>p*l.n,1)!==n){\n      let zOnlyText=false;\n      try{const tData=await meta(\'ImageTextInfo\'),tt=tData?.SLxImageTextInfo||tData||{}, line=Object.values(tt).find(v=>typeof v===\'string\'&&/Dimensions:/i.test(v))?.match(/Dimensions:[^\\r\\n]*/i)?.[0]||\'\';\n        const x=k=>+(line.match(new RegExp(\'(?:^|[^a-z])\'+k+\'\\\\s*\\\\((\\\\d+)\\\\)\',\'i\'))?.[1]||1);\n        zOnlyText=x(\'Z\')===n&&x(\'T\')===1&&x(\'XY\')===1&&x(\'P\')===1&&!loops.some(l=>l.k===\'t\'||l.k===\'p\');\n      }catch(e){}\n      if(options.allZ||zOnlyText){loops.length=0;if(n>1)loops.push({k:\'z\',n,ep:{},type:4});confirmedZOverride=!!options.allZ;}\n      else {const e=new Error(\'Could not verify the ND2 frame axes (\'+n+\' indexed frames). Retry as a single Z-stack only if you know it has one position and one time point.\');e.code=\'ND2_AXES\';throw e;}\n    }\n    const tLoop=loops.find(l=>l.k===\'t\'), zLoop=loops.find(l=>l.k===\'z\'), np=loops.find(l=>l.k===\'p\')?.n||1, T=tLoop?.n||1,Z=zLoop?.n||1;\n    const umZ=Math.abs(Number(zLoop?.ep.dZStep||zLoop?.ep.dStep)||0)||null, secT=tLoop?.type===1&&Number(tLoop.ep.dPeriod)>0?tLoop.ep.dPeriod/1000:null;\n    const L=PM.sPicturePlanes?.sPlaneNew||PM.sPicturePlanes?.sPlane||{}, names=[],colors=[],order=[], channelMeta=[];\n    const obj=CAL.sObjective&&typeof CAL.sObjective===\'object\'?CAL.sObjective:{};\n    const posNum=v=>Number(v)>0?Number(v):null, str=v=>typeof v===\'string\'&&v.trim()?v.trim():null;\n    const acquisition={significantBits:posNum(A.uiBpcSignificant),microscope:str(PM.wsMicroscopeName)||str(PM.wsMicroscopeModel),objective:str(PM.wsObjectiveName)||str(obj.wsName)||str(CAL.sObjective),magnification:posNum(PM.dObjectiveMag||obj.dMagnification),na:posNum(PM.dObjectiveNA||obj.dNA),refractiveIndex:posNum(PM.dRefractIndex1||PM.dRefractIndex),channels:channelMeta};\n    const clr=x=>[0,1,2].map(i=>((x>>>(8*i))&255).toString(16).padStart(2,\'0\')).join(\'\');\n    let ci=0;\n    for(const k of Object.keys(L).filter(k=>/^a\\d+$/.test(k)).sort((a,b)=>+a.slice(1)-+b.slice(1))){\n      const p=L[k], name=p.sDescription||p.sOpticalConfigName||\'\', col=p.uiColor, count=Number(p.uiCompCount)||1;\n      const settings=PM.sSampleSetting||PM.sPicturePlanes?.sSampleSetting||{}, idx=Number(p.uiSampleIndex)||Number(k.slice(1)),\n        entries=Object.values(settings).filter(x=>x&&typeof x===\'object\'&&x.pCameraSetting),setting=settings[\'a\'+idx]||settings[k]||(entries.length===1?entries[0]:{});\n      const cm=setting.pCameraSetting||p.pCameraSettings||p.sCameraSettings||p.sCameraSetting||p.CameraSettings||{}, exp=posNum(p.dExposureTime||cm.dExposureTime||cm.dExposure||cm.PropertiesQuality?.Exposure), probe=p.pFluorescentProbe||{},\n        fmt=cm.FormatQuality?.fmtDesc||{}, bx=posNum(fmt.dBinningX||cm.dCamBinningX), by=posNum(fmt.dBinningY||cm.dCamBinningY);\n      const cc={label:name||\'Channel \'+(ci+1),exposureMs:exp?[exp,exp]:null,detector:str(cm.CameraUserName||cm.CameraUniqueName||cm.sCameraName||p.sCameraName),binning:bx&&by?bx+\' × \'+by:null,gain:posNum(cm.dGain||cm.PropertiesQuality?.GainMultiplier),excitationNm:posNum(p.dExcitationWavelength||probe.dExcitationWavelength),emissionNm:posNum(p.dEmissionWavelength||probe.dEmissionWavelength)};\n      if(count===1){channelMeta.push(cc);names.push(name);colors.push(Number.isFinite(col)?clr(col):\'\');order.push(ci);}\n      else if(count===3){channelMeta.push(...[\'Red\',\'Green\',\'Blue\'].map(a=>({...cc,label:(name+\' \'+a).trim()})));names.push(name+\' Red\',name+\' Green\',name+\' Blue\');colors.push(\'FF0000\',\'00FF00\',\'0000FF\');order.push(ci+2,ci+1,ci);}\n      else fail(\'Unsupported ND2 channel layout.\');\n      ci+=count;\n    }\n    if(order.length&&order.length!==C)fail(\'ND2 channel count does not match the image data.\');\n    if(!order.length)for(let i=0;i<C;i++)order.push(i);\n    if(np!==1||T!==1||Z!==n)fail(\'Choose a single position and time point for projection.\');\n    const frames=[];\n    for(let z=0;z<Z;z++){\n      const off=map.get(\'ImageDataSeq|\'+z+\'!\');\n      if(off===undefined)fail(\'Missing Z plane\');\n      const {at,len}=await block(off);\n      if(len<8)fail(\'Truncated Z plane\');\n      frames.push([at+8,len-8,A.eCompression===0||(len-8!==expected&&A.eCompression!==2)]);\n    }\n    return {W,H,C,Z,kind,width,order,names,frames,umZ,colors,acquisition,umX:um,umY:um&&um*aspect};\n  }\nconst fd=fs.openSync(process.argv[1],\'r\');\nnd2({fd,size:fs.fstatSync(fd).size}).then(meta=>process.stdout.write(JSON.stringify(meta)))\n .catch(e=>{console.error(e.message);process.exitCode=1}).finally(()=>fs.closeSync(fd));\n'
def raw_target(source, output, index, dtype):
    """Keep one frame in memory, and write lossless C/Z/Y/X chunks for remote viewing."""
    import json
    import zlib
    h, w, c, z = (index[k] for k in ("H", "W", "C", "Z"))
    if z != len(index["frames"]) or z < 1:
        raise ValueError("Incomplete ND2 stack")
    root = output / (source.name + ".raw.ome.zarr")
    root.mkdir(mode=0o700)
    level = root / "0"
    level.mkdir(mode=0o700)
    th, tw = min(1024, h), min(1024, w)
    def write(plane, frame):
        for channel, offset in enumerate(index["order"]):
            for j, y in enumerate(range(0, h, th)):
                for i, x in enumerate(range(0, w, tw)):
                    tile = frame[y:y+th, x:x+tw, offset]
                    if tile.shape != (th, tw):
                        edge = np.zeros((th, tw), dtype=dtype)
                        edge[:tile.shape[0], :tile.shape[1]] = tile
                        tile = edge
                    (level / f"{channel}.{plane}.{j}.{i}").write_bytes(zlib.compress(tile.tobytes(), 1))

    def finish(info, names):
        axes = [dict(name="c", type="channel")]
        scale = [1]
        for a in "zyx":
            step = index.get("um"+a.upper())
            axis = dict(name=a, type="space")
            if step and step > 0:
                axis["unit"] = "micrometer"
            else:
                step = 1
            axes.append(axis)
            scale.append(step)
        channels = [dict(label=name) for name in names]
        for ch, color in zip(channels, index["colors"]):
            if color:
                ch["color"] = color
        array = dict(zarr_format=2, shape=[c,z,h,w], chunks=[1,1,th,tw], dtype=dtype.str,
                     compressor=dict(id="zlib", level=1), fill_value=0, order="C", filters=None, dimension_separator=".")
        dataset = dict(path="0", coordinateTransformations=[dict(type="scale",scale=scale)])
        attrs = dict(multiscales=[dict(version="0.4",axes=axes,datasets=[dataset])],
                     omero=dict(name=source.name,channels=channels),
                     mpsRaw=dict(file=source.name,bytes=info.st_size,channels=c,planes=z,width=w,height=h,
                                 dtype=dtype.str,acquisition=index["acquisition"]))
        (root / ".zgroup").write_text(json.dumps(dict(zarr_format=2)))
        (level / ".zarray").write_text(json.dumps(array))
        (root / ".zattrs").write_text(json.dumps(attrs, allow_nan=False))
    return write, finish


def project_nd2(source, output, info, node):
    import json
    import subprocess
    import tifffile
    import zlib
    result = subprocess.run([node, "-e", INDEX_JS, str(source)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, check=True, timeout=120)
    index = json.loads(result.stdout)
    h, w, c = (index[k] for k in ("H", "W", "C"))
    dtype = np.dtype("<" + index["kind"])
    stride = index["width"]
    expected = stride * h
    if expected > 2**30 or stride < w*c*dtype.itemsize or sorted(index["order"]) != list(range(c)):
        raise ValueError("Unsupported ND2 frame dimensions or channels.")
    write_plane, finish = raw_target(source, output, index, dtype)
    projected = None
    with source.open("rb") as f:
        for plane, (at, length, compressed) in enumerate(index["frames"]):
            if length > 2**30 or at+length > info.st_size:
                raise ValueError("Invalid frame size.")
            f.seek(at)
            data = f.read(length)
            if compressed:
                dec = zlib.decompressobj()
                data = dec.decompress(data, expected+1)
                if not dec.eof:
                    raise ValueError("Incomplete or oversized compressed frame.")
            if len(data) != expected:
                raise ValueError("ND2 frame length mismatch.")
            frame = np.ndarray((h, w, c), dtype, data, strides=(stride, c*dtype.itemsize, dtype.itemsize))
            write_plane(plane, frame)
            if projected is None:
                projected = frame.copy()
            else:
                np.maximum(projected, frame, out=projected)
            del frame, data
    after = source.stat()
    if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
        raise ValueError("Image changed during projection.")
    pixels = np.ascontiguousarray(projected.transpose(2, 0, 1)[index["order"]])
    names = [str(n or "Channel "+str(i+1)) for i,n in enumerate(index["names"] or [None]*c)]
    finish(info, names)
    meta = {"axes":"CYX", "Channel":{"Name":names}}
    for axis in ("X","Y"):
        value = index["um"+axis]
        if value and value > 0:
            meta["PhysicalSize"+axis] = value
            meta["PhysicalSize"+axis+"Unit"] = "µm"
    tifffile.imwrite(output/(source.name+".mip.ome.tif"), pixels, tile=(256,256), photometric="minisblack",
                     ome=True, metadata=meta)
    lib.build(lambda i:pixels[i], w, h, c, dtype, str(output/(source.name+".mpsov")),
              {"file":source.name, "bytes":info.st_size, "mtime":int(info.st_mtime)}, names, index["Z"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tiff")
    parser.add_argument("--output", required=True)
    parser.add_argument("--companion")
    parser.add_argument("--node", default="node")
    args, _ = parser.parse_known_args()
    import tifffile
    source = Path(args.tiff)
    output = Path(args.output)
    output.mkdir(mode=0o700)
    name = source.name
    info = os.stat(source)  # follows the link to the original file
    if source.suffix.lower() == ".nd2":
        project_nd2(source, output, info, args.node)
        return
    with tifffile.TiffFile(source) as tif:
        first = tif.pages[0]
        height, width = first.shape[:2]
        dtype = first.dtype
        if args.companion:
            channels, depth, ifd, names = lib.ome_layout(args.companion, name)
        else:
            channels, depth, ifd, names = len(tif.pages), 1, {(c, 0): c for c in range(len(tif.pages))}, []

        def planes(c):
            projected = None
            for z in range(depth):
                page = tif.pages[ifd[(c, z)]].asarray()
                projected = page if projected is None else np.maximum(projected, page)
            return projected

        lib.build(planes, width, height, channels, dtype, str(output / (name + ".mpsov")),
                  {"file": name, "bytes": info.st_size, "mtime": int(info.st_mtime)}, names, depth)
    print("Done:", output / (name + ".mpsov"), flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(str(error))
