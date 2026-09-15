#!/usr/bin/env python3
"""Filter a read-only winner/run export against archived result artifacts.

The input is JSONL produced by the documented mode-filtered SQL query; this
script never connects to or writes the database.
"""
import argparse,glob,json,uuid
from pathlib import Path

def main():
 p=argparse.ArgumentParser(); p.add_argument('--input',type=Path,required=True); p.add_argument('--archive-results',type=Path,required=True); p.add_argument('--output',type=Path,required=True); a=p.parse_args()
 rows=[json.loads(x) for x in a.input.read_text().splitlines() if x.strip()]
 ids=set()
 for f in a.archive_results.rglob('*.parquet'):
  try: ids.add(str(uuid.UUID(f.stem)))
  except ValueError: pass
 matched=[]; ex={'no_archive_artifact':0,'param_mismatch':0,'strategy_or_instrument_mismatch':0}
 for r in rows:
  if str(r['run_id']) not in ids: ex['no_archive_artifact']+=1; continue
  if r['winner_parameters'] != r['run_parameters']: ex['param_mismatch']+=1; continue
  if r['winner_strategy'] != r['run_strategy'] or r['winner_instrument'] != r['run_instrument']: ex['strategy_or_instrument_mismatch']+=1; continue
  matched.append(r)
 out={'schema':'historical-winner-cohort/v1','known_at':'2026-04-20T00:00:00+00:00','classification':'discovered and original discovery filters passed; edge validation timestamp unavailable','source_query_mode':'optimization_mode IS NULL','source_query_cutoff':'w.created_at <= 2026-04-20T00:00:00 (validated_at not required; legacy nullable field)','source_code_revision':'b7c2c553188810d4d8431389a450cbb4c5e78594','source_filter':'winner insertion occurs after winner qualification filters and commits status=discovered (engine/src/main.py); edge_validated_at is a later OOS verdict','rows_before_exclusion':len(rows),'matched_archived_exact':len(matched),'exclusions':ex,'winners':matched}
 a.output.write_text(json.dumps(out,indent=2,sort_keys=True)+'\n'); print(json.dumps({'rows':len(rows),'matched':len(matched),'exclusions':ex}))
if __name__=='__main__': main()
