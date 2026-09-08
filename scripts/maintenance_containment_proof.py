"""Closed signed attestation transport; deliberately does not manufacture proofs.

The independent deployment verifier owns signing and the observation artifacts.
The recovery coordinator and entry producer must never hold its key/connection.
"""
from datetime import datetime
import re
from uuid import UUID

DOMAIN = b'ralph:maintenance-binding:v1|'
FIELDS = frozenset('proof_id inventory_id incident_id owner_id host hold_id generation verifier_id observed_at expires_at deployed_commit deployed_tree_sha256 inventory_manifest_sha256 external_boundary_sha256 runtime_host runtime_boot_id runtime_pid runtime_started_at runtime_producer_id runtime_db_role producer_set_sha256 external_boundary_kind'.split())


def canonical_bytes(proof):
    if type(proof) is not dict or set(proof) != FIELDS:
        raise ValueError('closed maintenance proof schema required')
    if any(type(v) is not str or '|' in v or len(v)>256 for v in proof.values()):
        raise ValueError('invalid maintenance proof field')
    for field in ('proof_id','inventory_id','incident_id','hold_id','runtime_boot_id'):
        if str(UUID(proof[field])) != proof[field]:
            raise ValueError('canonical UUID required')
    for field in ('deployed_tree_sha256','inventory_manifest_sha256','external_boundary_sha256','producer_set_sha256'):
        if not re.fullmatch('[0-9a-f]{64}',proof[field]):
            raise ValueError('SHA256 required')
    if not re.fullmatch('[0-9a-f]{40}',proof['deployed_commit']):
        raise ValueError('deployed commit required')
    for field in ('owner_id','verifier_id','runtime_db_role'):
        if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._:-]{0,127}',proof[field]):
            raise ValueError('invalid principal')
    if not re.fullmatch('[1-9][0-9]{0,17}',proof['generation']) or not re.fullmatch('[1-9][0-9]{0,9}',proof['runtime_pid']) or int(proof['runtime_pid'])>2147483647:
        raise ValueError('invalid generation or process')
    if (proof['host'],proof['runtime_host'],proof['runtime_producer_id'],proof['external_boundary_kind']) != ('nt-windows','ralph-live','ralph-live-entry','native_entry_disabled_and_external_senders_denied'):
        raise ValueError('unsupported containment boundary')
    dates={key:datetime.fromisoformat(proof[key].replace('Z','+00:00')) for key in ('observed_at','expires_at','runtime_started_at')}
    if any(v.tzinfo is None or v.utcoffset().total_seconds()!=0 for v in dates.values()):
        raise ValueError('UTC observation timestamps required')
    if not 0<(dates['expires_at']-dates['observed_at']).total_seconds()<=120 or dates['runtime_started_at']>dates['observed_at']:
        raise ValueError('invalid evidence lifetime')
    return DOMAIN+'|'.join(proof[key] for key in sorted(proof)).encode('utf-8')


def publish(connection, proof, signature):
    """Publish externally signed proof through the isolated verifier DB login.

    Transaction ownership remains with the caller. No boolean assertions or key
    material are accepted, and this routine does not refresh observation times.
    """
    from psycopg2.extras import Json
    canonical_bytes(proof)
    if type(signature) is not bytes or len(signature)!=32:
        raise ValueError('32-byte signature required')
    with connection.cursor() as cursor:
        cursor.execute('SELECT session_user')
        if cursor.fetchone()[0]!='ralph_nt_containment_verifier':
            raise ValueError('isolated verifier connection required')
        cursor.execute('SELECT public.production_maintenance_publish_binding(%s,%s)',(Json(proof),signature))
        return cursor.fetchone()[0] is True
