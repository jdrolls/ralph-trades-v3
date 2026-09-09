import React from 'react';
import { describe, expect, test } from 'bun:test';
import { renderToStaticMarkup } from 'react-dom/server';
import ScoreHistogram, { buildHistogramSeries } from './ScoreHistogram';

const render = (props) => renderToStaticMarkup(React.createElement(ScoreHistogram, {
  showTimeFilter: false,
  showImprovement: false,
  showMedian: false,
  ...props,
}));

describe('ScoreHistogram mode-aware bins', () => {
  test('eval data fills the 0-100 axis and keeps provided buckets', () => {
    const data = [
      { bucket: 0, count: 4, percentage: 20 },
      { bucket: 50, count: 8, percentage: 40 },
      { bucket: 100, count: 8, percentage: 40 },
    ];
    const html = render({
      data,
      metadata: { mode: 'eval', score_units: 'eval_score', bin_width: 10, period: '7d' },
      title: 'Eval Score Distribution',
    });
    expect(html).toContain('0:4');
    expect(html).toContain('50:8');
    expect(html).toContain('100:8');
    expect(html).toContain('Eval score');
    const series = buildHistogramSeries(data, { mode: 'eval', score_units: 'eval_score', bin_width: 10 });
    expect(series.map((row) => row.bucket)).toEqual([0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100]);
    expect(series.reduce((sum, row) => sum + row.count, 0)).toBe(20);
  });

  test('PA data keeps buckets above 100 including 48000', () => {
    const data = [
      { bucket: 0, count: 10, percentage: 16.7 },
      { bucket: 500, count: 20, percentage: 33.3 },
      { bucket: 48000, count: 30, percentage: 50 },
    ];
    const html = render({
      data,
      metadata: {
        mode: 'pa',
        score_units: 'pa_extraction_ev',
        bin_width: 5000,
        period: '7d',
        max_bucket: 48000,
      },
      title: 'PA Extraction EV Distribution',
    });
    expect(html).toContain('0:10');
    expect(html).toContain('500:20');
    expect(html).toContain('48000:30');
    expect(html).toContain('48000');
    expect(html).toContain('PA extraction EV ($)');
    expect(html).not.toContain('Poor (0-40)');
    const series = buildHistogramSeries(data, { mode: 'pa', score_units: 'pa_extraction_ev', bin_width: 5000 });
    expect(series.map((row) => row.bucket)).toEqual([0, 500, 48000]);
    expect(series).toHaveLength(3);
  });

  test('payload counts 10+20+30 stay visible and reconcile', () => {
    const data = [
      { bucket: 0, count: 10 },
      { bucket: 500, count: 20 },
      { bucket: 48000, count: 30 },
    ];
    const html = render({
      data,
      metadata: { mode: 'pa', score_units: 'pa_extraction_ev', bin_width: 5000 },
    });
    expect(html).toContain('10');
    expect(html).toContain('20');
    expect(html).toContain('30');
    expect(html).toContain('48000:30');
    const series = buildHistogramSeries(data, { mode: 'pa', bin_width: 5000 });
    expect(series.reduce((sum, row) => sum + row.count, 0)).toBe(60);
  });
});
