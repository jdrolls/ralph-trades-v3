#!/usr/bin/env python3
"""Materialize a source manifest using only files available at a cutoff.

A file is admissible only when both ctime and mtime are at or before cutoff.
The output records each selected file's stat times and SHA256, plus observed
calendar dates. It is intended for attended historical experiments.
"""
from __future__ import annotations
import argparse, hashlib, json, os
from datetime import datetime, timezone
from pathlib import Path
import pandas as pd

def sha256(p):
 h=hashlib.sha256()
 with p.open('rb') as f:
  for b in iter(lambda:f.read(1<<20), b''): h.update(b)
 return h.hexdigest()
def iso(ts): return datetime.fromtimestamp(ts,timezone.utc).isoformat()
def build(root,symbol,cutoff,output,frame_output=None):
 files=[]; rejected=[]
 for p in sorted(root.glob(f'*_{symbol}.parquet')):
  st=p.stat()
  if st.st_ctime <= cutoff.timestamp() and st.st_mtime <= cutoff.timestamp(): files.append((p,st))
  else: rejected.append({'path':str(p),'ctime':iso(st.st_ctime),'mtime':iso(st.st_mtime)})
 frames=[]
 for p,st in files:
  frames.append(pd.read_parquet(p))
 frame=pd.concat(frames).sort_index() if frames else pd.DataFrame()
 dates=sorted({str(x)[:10] for x in frame.index.astype(str)})
 result={'schema':'known-at-source-manifest/v1','symbol':symbol,'known_at':cutoff.isoformat(),'selected_file_count':len(files),'rejected_file_count':len(rejected),'selected_files':[{'path':str(p),'ctime':iso(st.st_ctime),'mtime':iso(st.st_mtime),'size':st.st_size,'sha256':sha256(p)} for p,st in files],'rejected_files':rejected,'rows':len(frame),'first_timestamp':str(frame.index.min()) if len(frame) else None,'last_timestamp':str(frame.index.max()) if len(frame) else None,'observed_dates':dates}
 if frame_output: frame.to_parquet(frame_output); result['frame_path']=str(frame_output); result['frame_sha256']=sha256(frame_output)
 output.write_text(json.dumps(result,indent=2,sort_keys=True)+'\n'); return result
def main():
 p=argparse.ArgumentParser(); p.add_argument('--daily-root',type=Path,required=True); p.add_argument('--symbol',required=True); p.add_argument('--known-at',required=True); p.add_argument('--output',type=Path,required=True); p.add_argument('--frame-output',type=Path); a=p.parse_args(); r=build(a.daily_root,a.symbol,datetime.fromisoformat(a.known_at.replace('Z','+00:00')),a.output,a.frame_output); print(json.dumps({k:r[k] for k in ('symbol','selected_file_count','rows','first_timestamp','last_timestamp')}))
if __name__=='__main__': main()
