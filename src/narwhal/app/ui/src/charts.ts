import stringWidth from 'string-width';
import {against, clip, glyph, plain, rate, type Row, s, seconds} from './draw.js';
import type {Fleet, Segment, Series} from './protocol.js';

const BRAILLE_BASE = 0x2800;
const DOT_BITS: readonly [readonly [number, number, number, number], readonly [number, number, number, number]] = [
  [0x01, 0x02, 0x04, 0x40],
  [0x08, 0x10, 0x20, 0x80],
];

type ChartSeries = {
  label: string;
  values: Series;
  token: string;
  asciiGlyph: string;
};

type FigureSpec = {
  title: string;
  summary: Row;
  series: ChartSeries[];
  slo: number | null;
  sloLabel: string;
  formatTick: (value: number) => string;
  stepS: number;
  switchFrames: number[];
};

function mergeRow(cells: Segment[]): Row {
  const row: Row = [];
  for (const [text, token] of cells) {
    const last = row.at(-1);
    if (last && last[1] === token) last[0] += text;
    else row.push([text, token]);
  }
  return row;
}

function drawBrailleLine(
  x0: number,
  y0: number,
  x1: number,
  y1: number,
  subW: number,
  subH: number,
  masks: number[][],
  tokens: string[][],
  token: string,
) {
  const dx = Math.abs(x1 - x0);
  const sx = x0 < x1 ? 1 : -1;
  const dy = -Math.abs(y1 - y0);
  const sy = y0 < y1 ? 1 : -1;
  let err = dx + dy;
  let cx = x0;
  let cy = y0;
  while (true) {
    if (cx >= 0 && cx < subW && cy >= 0 && cy < subH) {
      const col = cx >> 1;
      const row = cy >> 2;
      masks[row]![col]! |= DOT_BITS[cx & 1]![cy & 3]!;
      if (!tokens[row]![col] || tokens[row]![col] === 'warn') tokens[row]![col] = token;
    }
    if (cx === x1 && cy === y1) break;
    const e2 = 2 * err;
    if (e2 >= dy) {
      err += dy;
      cx += sx;
    }
    if (e2 <= dx) {
      err += dx;
      cy += sy;
    }
  }
}

function renderFigure(
  spec: FigureSpec,
  width: number,
  plotRows: number,
  compact: boolean,
  asciiMode: boolean,
): Row[] {
  const maxPoints = Math.max(2, ...spec.series.map(item => item.values.length));
  const finite: number[] = [];
  for (const item of spec.series) {
    for (const val of item.values) {
      if (val !== null && Number.isFinite(val)) finite.push(val);
    }
  }
  if (spec.slo !== null && spec.slo > 0) finite.push(spec.slo);
  const yLow = 0;
  const rawMax = finite.length > 0 ? Math.max(...finite) : 1;
  const yHigh = rawMax > 0 ? rawMax * 1.08 : 1;

  const topTick = spec.formatTick(yHigh);
  const midTick = spec.formatTick(yHigh * 0.5);
  const botTick = spec.formatTick(yLow);
  const axisW = Math.max(5, stringWidth(topTick), stringWidth(midTick), stringWidth(botTick));
  const gutterW = axisW + 2;
  const plotCols = Math.max(8, width - gutterW);
  const windowSamples = Math.min(maxPoints, plotCols * (asciiMode ? 1 : 2));
  const spanS = Math.max(1, Math.round(windowSamples * spec.stepS));

  const subW = plotCols * 2;
  const subH = plotRows * 4;
  const masks = Array.from({length: plotRows}, () => Array<number>(plotCols).fill(0));
  const cellTokens = Array.from({length: plotRows}, () => Array<string>(plotCols).fill(''));
  const asciiGrid = Array.from({length: plotRows}, () => Array<string>(plotCols).fill(' '));

  const toSubY = (val: number) => {
    const clamped = Math.max(yLow, Math.min(yHigh, val));
    const share = (clamped - yLow) / (yHigh - yLow);
    return subH - 1 - Math.round(share * (subH - 1));
  };

  if (spec.slo !== null && spec.slo > 0 && spec.slo <= yHigh) {
    const ry = toSubY(spec.slo);
    const sloRow = Math.max(0, Math.min(plotRows - 1, ry >> 2));
    const sloBit = DOT_BITS[0]![ry & 3]!;
    for (let col = 0; col < plotCols; col += 2) {
      masks[sloRow]![col]! |= sloBit;
      cellTokens[sloRow]![col] = 'warn';
      asciiGrid[sloRow]![col] = '-';
    }
  }

  for (const item of spec.series) {
    const tail = item.values.slice(-windowSamples);
    if (tail.length === 0) continue;
    const denom = Math.max(1, tail.length - 1);
    let prev: [number, number] | null = null;
    for (let idx = 0; idx < tail.length; idx++) {
      const val = tail[idx] ?? null;
      if (val === null || !Number.isFinite(val)) {
        prev = null;
        continue;
      }
      const sx = tail.length === 1 ? subW - 1 : Math.round((idx / denom) * (subW - 1));
      const sy = toSubY(val);
      if (asciiMode) {
        const cCol = Math.max(0, Math.min(plotCols - 1, sx >> 1));
        const cRow = Math.max(0, Math.min(plotRows - 1, sy >> 2));
        asciiGrid[cRow]![cCol] = item.asciiGlyph;
        cellTokens[cRow]![cCol] = item.token;
      } else if (prev !== null) {
        drawBrailleLine(prev[0], prev[1], sx, sy, subW, subH, masks, cellTokens, item.token);
      } else {
        drawBrailleLine(sx, sy, sx, sy, subW, subH, masks, cellTokens, item.token);
      }
      prev = [sx, sy];
    }
  }

  const switchCols = new Set<number>();
  const startFrame = Math.max(0, maxPoints - windowSamples);
  const frameDenom = Math.max(1, windowSamples - 1);
  for (const frameIdx of spec.switchFrames) {
    if (frameIdx >= startFrame && frameIdx < maxPoints) {
      const rel = frameIdx - startFrame;
      const col = windowSamples <= 1 ? plotCols - 1 : Math.round((rel / frameDenom) * (plotCols - 1));
      switchCols.add(Math.max(0, Math.min(plotCols - 1, col)));
    }
  }

  const rows: Row[] = [];
  const legendParts: Row = [];
  for (const item of spec.series) {
    const mark = plain() ? item.asciiGlyph : '━';
    legendParts.push(s(`  ${mark} ${item.label}`, item.token));
  }
  if (spec.slo !== null && spec.slo > 0) {
    const sloMark = asciiMode ? '-' : '┈';
    legendParts.push(s(`  ${sloMark} ${spec.sloLabel}`, 'warn'));
  }
  if (switchCols.size > 0) {
    const swMark = asciiMode ? '^' : '▲';
    legendParts.push(s(`  ${swMark} switch`, 'info'));
  }
  rows.push([s(spec.title, 'strong'), s('  '), ...spec.summary, ...(compact && width < 90 ? [] : legendParts)]);

  const bar = glyph.gutter();
  const midRow = plotRows >> 1;
  for (let rIdx = 0; rIdx < plotRows; rIdx++) {
    const label =
      rIdx === 0
        ? topTick.padStart(axisW)
        : rIdx === plotRows - 1
          ? botTick.padStart(axisW)
          : rIdx === midRow && plotRows >= 3
            ? midTick.padStart(axisW)
            : ' '.repeat(axisW);
    const cells: Segment[] = [];
    for (let cIdx = 0; cIdx < plotCols; cIdx++) {
      const ch = asciiMode ? asciiGrid[rIdx]![cIdx]! : String.fromCodePoint(BRAILLE_BASE + masks[rIdx]![cIdx]!);
      cells.push([ch, cellTokens[rIdx]![cIdx]!]);
    }
    rows.push([s(`${label} ${bar}`, 'muted'), ...mergeRow(cells)]);
  }

  const corner = asciiMode ? '+' : '└';
  const ruleChar = glyph.rule();
  const swGlyph = asciiMode ? '^' : '▲';
  const leftTime = `-${spanS}s`;
  const rightTime = 'now';

  if (compact) {
    const innerCols = Math.max(2, plotCols - leftTime.length - rightTime.length - 2);
    const innerSwitchCols = new Set<number>();
    for (const col of switchCols) {
      innerSwitchCols.add(Math.round((col / Math.max(1, plotCols - 1)) * Math.max(0, innerCols - 1)));
    }
    const axisSegs: Segment[] = [];
    for (let cIdx = 0; cIdx < innerCols; cIdx++) {
      const hasSwitch = innerSwitchCols.has(cIdx);
      axisSegs.push([hasSwitch ? swGlyph : ruleChar, hasSwitch ? 'info' : 'muted']);
    }
    rows.push([
      s(`${' '.repeat(axisW)} ${corner}`, 'muted'),
      s(`${leftTime} `, 'muted'),
      ...mergeRow(axisSegs),
      s(` ${rightTime}`, 'muted'),
    ]);
  } else {
    const axisSegs: Segment[] = [];
    for (let cIdx = 0; cIdx < plotCols; cIdx++) {
      const hasSwitch = switchCols.has(cIdx);
      axisSegs.push([hasSwitch ? swGlyph : ruleChar, hasSwitch ? 'info' : 'muted']);
    }
    rows.push([s(`${' '.repeat(axisW)} ${corner}`, 'muted'), ...mergeRow(axisSegs)]);
    const center = switchCols.size > 0 ? `${switchCols.size} role switch(es)` : 'time';
    const avail = Math.max(1, plotCols - leftTime.length - rightTime.length);
    const clippedCenter = clip(center, Math.max(0, avail - 2));
    const leftPad = Math.max(1, (avail - stringWidth(clippedCenter)) >> 1);
    const rightPad = Math.max(1, avail - stringWidth(clippedCenter) - leftPad);
    rows.push([
      s(' '.repeat(gutterW) + leftTime + ' '.repeat(leftPad) + clippedCenter + ' '.repeat(rightPad) + rightTime, 'muted'),
    ]);
  }

  return rows;
}

function sloSummary(p50: number | null, p95: number | null, slo: number | null): Row {
  const p95Tone = against(p95, slo);
  const breach = p95 !== null && slo !== null && slo > 0 && p95 > slo;
  const okNote = slo !== null && slo > 0 ? (breach ? ' (OVER SLO)' : ' (within SLO)') : '';
  return [
    s('p50 ', 'muted'),
    s(seconds(p50), against(p50, slo)),
    s('  p95 ', 'muted'),
    s(`${seconds(p95)}${plain() && breach ? '!' : ''}`, p95Tone),
    ...(slo !== null && slo > 0 ? [s(`  SLO ${seconds(slo)}${okNote}`, breach ? 'bad' : 'muted')] : []),
  ];
}

export function renderCharts(
  fleet: Fleet | undefined,
  width: number,
  room: number,
  compact: boolean,
  asciiMode: boolean,
): Row[] {
  if (!fleet) return [[s('No fleet selected', 'muted')]];
  if (!fleet.reachable || !fleet.figures) {
    return [[s(fleet.waiting ? 'Waiting for router metrics' : `Cannot chart ${fleet.name}: ${fleet.trouble}`, 'muted')]];
  }
  const {ttft_s: ttft, tpot_s: tpot, requests_per_second: reqs, output_tokens_per_second: toks} = fleet.figures;
  const ttftSlo = fleet.slo?.ttft_s ?? null;
  const tpotSlo = fleet.slo?.tpot_s ?? null;
  const switchFrames = [...(fleet.switch_frames ?? [])];
  if (switchFrames.length === 0 && (fleet.recent?.length ?? 0) > 0) {
    const len = Math.max(2, ttft.series.length);
    for (const flip of fleet.recent ?? []) {
      const stepsAgo = flip.age_s !== null ? Math.round(flip.age_s / Math.max(0.2, fleet.step_s)) : 1;
      switchFrames.push(Math.max(0, len - 1 - stepsAgo));
    }
  }

  const overheadPerFigure = compact ? 2 : 3;
  const gapRows = compact ? 0 : 2;
  const plotRows = Math.max(2, Math.min(12, Math.floor((room - 3 * overheadPerFigure - gapRows) / 3)));

  const figures: FigureSpec[] = [
    {
      title: compact ? 'TTFT' : 'Time to first token (TTFT)',
      summary: sloSummary(ttft.p50, ttft.p95, ttftSlo),
      series: [
        {label: 'p95', values: ttft.series, token: against(ttft.p95, ttftSlo) || 'ok', asciiGlyph: '*'},
        ...(ttft.p50_series ? [{label: 'p50', values: ttft.p50_series, token: 'info', asciiGlyph: '+'}] : []),
      ],
      slo: ttftSlo,
      sloLabel: `SLO ${seconds(ttftSlo)}`,
      formatTick: value => seconds(value),
      stepS: fleet.step_s,
      switchFrames,
    },
    {
      title: compact ? 'TPOT' : 'Time per output token (TPOT)',
      summary: sloSummary(tpot.p50, tpot.p95, tpotSlo),
      series: [
        {label: 'p95', values: tpot.series, token: against(tpot.p95, tpotSlo) || 'ok', asciiGlyph: '*'},
        ...(tpot.p50_series ? [{label: 'p50', values: tpot.p50_series, token: 'info', asciiGlyph: '+'}] : []),
      ],
      slo: tpotSlo,
      sloLabel: `SLO ${seconds(tpotSlo)}`,
      formatTick: value => seconds(value),
      stepS: fleet.step_s,
      switchFrames,
    },
    {
      title: compact ? 'Throughput' : 'Throughput (tok/s & req/s)',
      summary: [
        s('tok/s ', 'muted'),
        s(rate(toks.value), 'decode'),
        s('  req/s ', 'muted'),
        s(rate(reqs.value), 'prefill'),
      ],
      series: [
        {label: 'tok/s', values: toks.series, token: 'decode', asciiGlyph: '*'},
        {label: 'req/s', values: reqs.series, token: 'prefill', asciiGlyph: '+'},
      ],
      slo: null,
      sloLabel: '',
      formatTick: value => (value >= 100 ? `${Math.round(value)}` : value === 0 ? '0' : value.toFixed(1)),
      stepS: fleet.step_s,
      switchFrames,
    },
  ];

  return figures.flatMap((fig, idx) => {
    const rendered = renderFigure(fig, width, plotRows, compact, asciiMode);
    return !compact && idx > 0 ? [[], ...rendered] : rendered;
  });
}
