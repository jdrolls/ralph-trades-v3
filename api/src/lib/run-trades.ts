/**
 * Decode #1704 run_trade_artifacts rows and fall back to legacy JSONB trades.
 * Checksum is sha256 of the stored compressed bytes. Fail loud on mismatch.
 */

import { createHash } from 'node:crypto';
import { gunzipSync } from 'node:zlib';

export const TRADE_ARTIFACT_SCHEMA = 'run-trades/v1';
export const TRADE_ARTIFACT_CODEC = 'gzip-json';

export type TradeArtifactRow = {
  artifact_payload?: Uint8Array | Buffer | string | null;
  checksum_sha256?: string | null;
  codec?: string | null;
  schema_version?: string | null;
  trade_count?: number | string | null;
  discovery_trades?: unknown;
};

export class TradeArtifactError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'TradeArtifactError';
  }
}

function asBuffer(payload: Uint8Array | Buffer | string): Buffer {
  if (typeof payload === 'string') {
    const hex = payload.startsWith('\\x') || payload.startsWith('\\X')
      ? payload.slice(2)
      : payload.startsWith('0x') || payload.startsWith('0X')
        ? payload.slice(2)
        : null;
    if (hex && /^[0-9a-fA-F]+$/.test(hex) && hex.length % 2 === 0) {
      return Buffer.from(hex, 'hex');
    }
    return Buffer.from(payload, 'utf8');
  }
  return Buffer.from(payload);
}

export function decodeTradeArtifact(args: {
  payload: Uint8Array | Buffer | string;
  checksumSha256: string;
  codec: string;
  schemaVersion: string;
}): unknown[] {
  if (args.schemaVersion !== TRADE_ARTIFACT_SCHEMA) {
    throw new TradeArtifactError(`unsupported schema_version ${args.schemaVersion}`);
  }
  if (args.codec !== TRADE_ARTIFACT_CODEC) {
    throw new TradeArtifactError(`unsupported codec ${args.codec}`);
  }
  const stored = asBuffer(args.payload);
  const digest = createHash('sha256').update(stored).digest('hex');
  if (digest !== args.checksumSha256) {
    throw new TradeArtifactError('checksum mismatch');
  }
  const decoded = JSON.parse(gunzipSync(stored).toString('utf8')) as unknown;
  if (!Array.isArray(decoded)) {
    throw new TradeArtifactError('decoded artifact is not a list');
  }
  return decoded;
}

export function selectDiscoveryTrades(row: TradeArtifactRow | undefined | null): unknown[] {
  if (!row) return [];
  if (row.artifact_payload != null && row.artifact_payload !== '') {
    return decodeTradeArtifact({
      payload: row.artifact_payload,
      checksumSha256: String(row.checksum_sha256 ?? ''),
      codec: String(row.codec ?? ''),
      schemaVersion: String(row.schema_version ?? ''),
    });
  }
  return Array.isArray(row.discovery_trades) ? row.discovery_trades : [];
}

export function discoveryTradeCount(row: TradeArtifactRow | undefined | null): number {
  if (!row) return 0;
  if (row.artifact_payload != null && row.artifact_payload !== '') {
    const n = Number(row.trade_count);
    if (Number.isFinite(n) && n >= 0) return n;
    return selectDiscoveryTrades(row).length;
  }
  return Array.isArray(row.discovery_trades) ? row.discovery_trades.length : 0;
}
