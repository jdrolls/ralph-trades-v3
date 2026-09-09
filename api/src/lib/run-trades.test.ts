import { describe, expect, test } from 'bun:test';
import { createHash } from 'node:crypto';
import { gzipSync } from 'node:zlib';
import {
  TRADE_ARTIFACT_CODEC,
  TRADE_ARTIFACT_SCHEMA,
  decodeTradeArtifact,
  discoveryTradeCount,
  selectDiscoveryTrades,
  TradeArtifactError,
} from './run-trades';

const trades = [
  { ExitTime: '2026-09-01T15:00:00', Direction: 'Long', Profit: 12.5 },
  { ExitTime: '2026-09-01T16:00:00', Direction: 'Short', Profit: -4 },
];

function encode(list: unknown[] = trades) {
  const payload = gzipSync(Buffer.from(JSON.stringify(list), 'utf8'));
  const checksum = createHash('sha256').update(payload).digest('hex');
  return { payload, checksum };
}

describe('decodeTradeArtifact', () => {
  test('roundtrips gzip-json trades', () => {
    const { payload, checksum } = encode();
    expect(decodeTradeArtifact({
      payload,
      checksumSha256: checksum,
      codec: TRADE_ARTIFACT_CODEC,
      schemaVersion: TRADE_ARTIFACT_SCHEMA,
    })).toEqual(trades);
  });

  test('checksum mismatch fails loud', () => {
    const { payload } = encode();
    expect(() => decodeTradeArtifact({
      payload,
      checksumSha256: '0'.repeat(64),
      codec: TRADE_ARTIFACT_CODEC,
      schemaVersion: TRADE_ARTIFACT_SCHEMA,
    })).toThrow(TradeArtifactError);
  });

  test('rejects unknown codec/schema', () => {
    const { payload, checksum } = encode();
    expect(() => decodeTradeArtifact({
      payload, checksumSha256: checksum, codec: 'parquet', schemaVersion: TRADE_ARTIFACT_SCHEMA,
    })).toThrow(/codec/);
    expect(() => decodeTradeArtifact({
      payload, checksumSha256: checksum, codec: TRADE_ARTIFACT_CODEC, schemaVersion: 'v0',
    })).toThrow(/schema_version/);
  });
});

describe('selectDiscoveryTrades / discoveryTradeCount', () => {
  test('prefers artifact over JSONB', () => {
    const { payload, checksum } = encode();
    const row = {
      artifact_payload: payload,
      checksum_sha256: checksum,
      codec: TRADE_ARTIFACT_CODEC,
      schema_version: TRADE_ARTIFACT_SCHEMA,
      trade_count: 2,
      discovery_trades: [{ Profit: 99 }],
    };
    expect(selectDiscoveryTrades(row)).toEqual(trades);
    expect(discoveryTradeCount(row)).toBe(2);
  });

  test('falls back to JSONB when no artifact payload', () => {
    const row = { discovery_trades: trades, trade_count: null };
    expect(selectDiscoveryTrades(row)).toEqual(trades);
    expect(discoveryTradeCount(row)).toBe(2);
  });

  test('empty / missing yields empty', () => {
    expect(selectDiscoveryTrades(undefined)).toEqual([]);
    expect(selectDiscoveryTrades({ discovery_trades: null })).toEqual([]);
    expect(discoveryTradeCount(undefined)).toBe(0);
  });
});
