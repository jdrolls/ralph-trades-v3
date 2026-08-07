import { describe, expect, test } from 'bun:test';
import {
  COVERAGE_GAP_EXIT_CODE,
  GUARD_REFUSAL_EXIT_CODE,
  resolveExitCode,
} from '../refresh_bench.ts';

const summary = (errors: string[], guardRefusals: string[], coverageGaps: string[]) => ({
  errors,
  guardRefusals,
  coverageGaps,
});

describe('Issue #1099: refresh bench exit-code precedence', () => {
  test.each([
    ['errors only', summary(['systemic'], [], []), 5],
    ['guard refusals only', summary([], ['guard'], []), GUARD_REFUSAL_EXIT_CODE],
    ['coverage gaps only', summary([], [], ['coverage']), COVERAGE_GAP_EXIT_CODE],
    ['errors outrank guard refusals', summary(['systemic'], ['guard'], []), 5],
    ['guard refusals outrank coverage gaps', summary([], ['guard'], ['coverage']), GUARD_REFUSAL_EXIT_CODE],
    ['no alarms', summary([], [], []), 0],
  ])('%s', (_name, s, expected) => {
    expect(resolveExitCode(s)).toBe(expected);
  });
});
