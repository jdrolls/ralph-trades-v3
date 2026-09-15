#!/usr/bin/env python3
"""Filter a read-only winner/run export against archived result artifacts.

The input is JSONL produced by the documented mode-filtered SQL query; this
script never connects to or writes the database.
"""
import argparse,glob,json,uuid,hashlib
from datetime import datetime, timezone
from pathlib import Path

def main():
 p=argparse.ArgumentParser(); p.add_argument('--input',type=Path,required=True); p.add_argument('--archive-results',type=Path,required=True); p.add_argument('--output',type=Path,required=True); p.add_argument('--known-at',required=True); a=p.parse_args()
 cutoff=datetime.fromisoformat(a.known_at.replace('Z','+00:00'))
 if cutoff.tzinfo is None: raise ValueError('--known-at must include timezone')
 cutoff=cutoff.astimezone(timezone.utc)
 rows=[json.loads(x) for x in a.input.read_text().splitlines() if x.strip()]
 ids=set()
 for f in a.archive_results.rglob('*.parquet'):
  try: ids.add(str(uuid.UUID(f.stem)))
  except ValueError: pass
 matched=[]; ex={'no_archive_artifact':0,'param_mismatch':0,'strategy_or_instrument_mismatch':0,'future_winner_created_at':0,'future_run_timestamp':0,'wrong_mode':0}
 for r in rows:
  if r.get('optimization_mode') is not None: ex['wrong_mode']+=1; continue
  invalid=False
  for field, key in (('winner_created_at','future_winner_created_at'),('run_timestamp','future_run_timestamp')):
   value=r.get(field)
   if value is None:
    ex[key]+=1; invalid=True; break
   parsed=datetime.fromisoformat(str(value).replace('Z','+00:00'))
   if parsed.tzinfo is None: parsed=parsed.replace(tzinfo=timezone.utc)
   if parsed.astimezone(timezone.utc)>cutoff:
    ex[key]+=1; invalid=True; break
  if invalid: continue
  if str(r['run_id']) not in ids: ex['no_archive_artifact']+=1; continue
  if r['winner_parameters'] != r['run_parameters']: ex['param_mismatch']+=1; continue
  if r['winner_strategy'] != r['run_strategy'] or r['winner_instrument'] != r['run_instrument']: ex['strategy_or_instrument_mismatch']+=1; continue
  matched.append(r)
 out={'schema':'historical-winner-cohort/v1','known_at':cutoff.isoformat(),'classification':'discovered and original discovery filters passed; edge validation timestamp unavailable','source_query_mode':'optimization_mode IS NULL','source_query':'BEGIN TRANSACTION READ ONLY; SELECT json_build_object(...) FROM winners w JOIN runs r ON r.id=w.run_id WHERE r.optimization_mode IS NULL AND w.created_at <= :known_at ORDER BY w.created_at,w.id; COMMIT;','source_query_cutoff':'w.created_at <= --known-at; per-row run_timestamp also checked','source_code_revision':'b7c2c553188810d4d8431389a450cbb4c5e78594','source_filter':'engine/src/main.py winner construction commits only after qualification checks; edge_validated_at is a later OOS verdict','input_sha256':hashlib.sha256(a.input.read_bytes()).hexdigest(),'rows_before_exclusion':len(rows),'matched_archived_exact':len(matched),'exclusions':ex,'winners':matched}
 a.output.write_text(json.dumps(out,indent=2,sort_keys=True)+'\n'); print(json.dumps({'rows':len(rows),'matched':len(matched),'exclusions':ex}))
if __name__=='__main__': main()
