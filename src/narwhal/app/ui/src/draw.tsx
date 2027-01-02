import {stripVTControlCharacters} from 'node:util';
import {Box, Text, useWindowSize} from 'ink';
import stringWidth from 'string-width';
import type {Look, Segment, Series} from './protocol.js';

export type Row = Segment[];
export type Cell = Row | ((width: number) => Row);
export type Column = {name: string | ((width: number) => string); right?: boolean; flex?: boolean};

let look: Look = {tokens: {}, emblem: [], splash: [], ascii: false, muted: true};
export const setLook = (next: Look) => {
  look = next;
};
export const emblem = () => look.emblem;
export const splash = () => look.splash;
export const hero = () => look.hero ?? [];
export const ascii = () => look.ascii;
export const plain = () => look.ascii || look.muted;
export const isAscii = () => look.ascii;
export const isMuted = () => look.muted;

const pick = (fancy: string, asciiGlyph: string) => (look.ascii ? asciiGlyph : fancy);
export const glyph = {
  cursor: () => pick('▸ ', '> '),
  rule: () => pick('─', '-'),
  gutter: () => pick('│', '|'),
  arrow: () => pick('→', '->'),
  up: () => pick('↑/↓', 'up/down'),
  dot: () => pick('·', '-'),
  caret: () => pick('█', '_'),
  ticks: () => pick('▁▂▃▄▅▆▇█', '.,:-=+*#'),
};

const UNSAFE = /[\p{Cc}\u2028\u2029\u202a-\u202e\u2066-\u2069]/u;
const clean = (text: string) => (UNSAFE.test(text) ? stripVTControlCharacters(text).replace(new RegExp(UNSAFE, 'gu'), ' ') : text);

export const s = (text: string | number, token = ''): Segment => [clean(String(text)), token];
export const widthOf = (row: Row) => row.reduce((total, [text]) => total + stringWidth(text), 0);
export const pad = (row: Row, width: number, right = false): Row => {
  const gap = s(' '.repeat(Math.max(0, width - widthOf(row))));
  return right ? [gap, ...row] : [...row, gap];
};

export const Line = ({row}: {row: Row}) => (
  <Text wrap="truncate">
    {row.length === 0
      ? ' '
      : row.map(([text, token], index) => (
          <Text key={index} {...look.tokens[token]}>
            {text}
          </Text>
        ))}
  </Text>
);
export const Lines = ({rows}: {rows: Row[]}) => (
  <Box flexDirection="column" flexShrink={0}>
    {rows.map((row, index) => (
      <Line key={index} row={row} />
    ))}
  </Box>
);

export function slice(count: number, at: number, room: number, fromHint?: number): {from: number; size: number; more: boolean} {
  const more = count > room;
  const size = more ? Math.max(1, room - 1) : count;
  const maxFrom = Math.max(0, count - size);
  if (fromHint !== undefined) {
    const base = Math.max(0, Math.min(fromHint, maxFrom));
    const from = at < base ? Math.max(0, at) : at >= base + size ? Math.min(maxFrom, at - size + 1) : base;
    return {from, size, more};
  }
  return {from: Math.max(0, Math.min(at - size + 1, maxFrom)), size, more};
}

export const extent = (from: number, size: number, count: number, noun: string): Row => [s(`  ${from + 1}-${from + size} of ${count} ${noun}`, 'muted')];

export function clip(text: string, width: number): string {
  if (stringWidth(text) <= width) return text;
  let kept = '';
  for (const ch of text) {
    if (stringWidth(kept + ch) > width - 1) break;
    kept += ch;
  }
  return `${kept}${look.ascii ? '.' : '…'}`;
}

function join(cells: Row[]): Row {
  return cells.flatMap((cell, index) => (index === 0 ? cell : [s('   '), ...cell]));
}

export function table(columns: Column[], rows: Cell[][], width: number, compact = false): Row[] {
  const title = (column: Column, size: number) => (typeof column.name === 'function' ? column.name(size) : column.name);
  const fixed = columns.map((column, index) =>
    column.flex ? 0 : Math.max(stringWidth(title(column, 0)), ...rows.map(row => widthOf(row[index] as Row))),
  );
  const spare = width - fixed.reduce((a, b) => a + b, 0) - 3 * (columns.length - 1);
  const sizes = columns.map((column, index) => (column.flex ? Math.max(0, spare) : fixed[index]!));
  const shown = columns.map((_, index) => index).filter(index => !columns[index]!.flex || spare >= 6);
  return [
    join(shown.map(index => pad([s(title(columns[index]!, sizes[index]!), 'strong')], sizes[index]!, columns[index]!.right))),
    ...(compact ? [] : [[s(glyph.rule().repeat(Math.max(0, width)))]]),
    ...rows.map(row =>
      join(
        shown.map(index => {
          const cell = row[index]!;
          return typeof cell === 'function' ? cell(sizes[index]!) : pad(cell, sizes[index]!, columns[index]!.right);
        }),
      ),
    ),
  ];
}

function upper(ordered: number[], slo: number | null): number {
  const count = ordered.length;
  const last = ordered[count - 1]!;
  if (count <= 2) return last;
  if (count === 3) {
    const median = ordered[1]!;
    return median > 0 && last > Math.max(median * 3, (slo ?? 0) * 2) ? median : last;
  }
  const q25 = ordered[Math.trunc(0.25 * (count - 1))]!;
  const q75 = ordered[Math.trunc(0.75 * (count - 1))]!;
  const iqr = Math.max(0, q75 - q25);
  const fence = iqr > 0 ? q75 + 2 * iqr : q75 > 0 ? q75 * 2 : last;
  const inliers = ordered.filter(value => value <= fence);
  return Math.max(ordered[Math.trunc(0.85 * (count - 1))]!, inliers.at(-1) ?? 0);
}

type Scale = {low: number; high: number};
function scale(values: Series, slo: number | null, zero = false): Scale | null {
  const ordered = values.filter(value => value !== null).sort((a, b) => a - b);
  if (ordered.length === 0) return null;
  const first = ordered[0]!;
  const last = ordered.at(-1)!;
  let low = first;
  let high = upper(ordered, slo);
  if (slo !== null && slo > 0) {
    low = Math.min(0, first);
    high = Math.max(slo, high);
  } else if (zero) {
    low = Math.min(0, first);
  } else if (high <= low && last > first) {
    low = first > 0 ? 0 : low;
    high = first > 0 ? first * 2 : last;
  }
  return {low, high};
}
const share = (value: number, {low, high}: Scale) => Math.max(0, Math.min(1, (value - low) / (high - low)));

export function trend(values: Series, slo: number | null = null): string {
  const size = scale(values, slo);
  if (size === null) return ' '.repeat(values.length);
  const ticks = glyph.ticks();
  return values.map(value => (value === null ? ' ' : size.high <= size.low ? ticks[3] : ticks[Math.trunc(share(value, size) * 7 + 0.5)])).join('');
}

export const against = (value: number | null, slo: number | null | undefined): string =>
  value === null || !slo ? '' : value > slo ? 'bad' : value >= 0.85 * slo ? 'warn' : 'ok';

function merge(cells: Segment[]): Row {
  const row: Row = [];
  for (const [text, token] of cells) {
    const last = row.at(-1);
    if (last && last[1] === token) last[0] += text;
    else row.push([text, token]);
  }
  return row;
}

const empty = (width: number): Row => (width > 0 ? [s((look.ascii ? '.' : look.muted ? '·' : '▁').repeat(width), 'rule')] : []);

export const bars =
  (values: Series, token: string, {slo = null, height = 1}: {slo?: number | null; height?: number} = {}) =>
  (width: number): Row[] => {
    const seen = values.slice(-Math.max(0, width));
    const size = scale(seen, slo, true);
    const ticks = glyph.ticks();
    const most = 8 * height - 1;
    const level = (value: number) => (size === null ? 0 : size.high <= size.low ? (value > 0 ? most : 1) : Math.max(1, Math.round(share(value, size) * most)));
    return Array.from({length: height}, (_, index) => {
      const floor = (height - 1 - index) * 8;
      const blank: Row = floor === 0 ? empty(width - seen.length) : width > seen.length ? [s(' '.repeat(width - seen.length))] : [];
      const cells = seen.map((value): Segment => {
        if (value === null) return floor === 0 ? s(empty(1)[0]![0], 'rule') : s(' ');
        const fill = Math.min(8, level(value) - floor);
        return fill <= 0 ? s(' ') : s(ticks[fill - 1]!, slo ? against(value, slo) : token);
      });
      return [...blank, ...merge(cells)];
    });
  };

export const history =
  (roles: string, states: string) =>
  (width: number): Row => {
    const shown = roles.slice(-width);
    const marks = states.slice(-width);
    const cells = [...shown].map((role, index): Segment => {
      const before = index === 0 ? role : shown[index - 1]!;
      const state = marks[index]!;
      if (plain()) {
        if (role === ' ') return s(' ');
        if (state === 'C') return s('~');
        if (state === 'X') return s('x');
        if (before !== ' ' && before !== role) return s('|');
        if (state === 'R') return s('.');
        return s(state === 'E' || state === 'Q' ? '-' : role);
      }
      if (state === 'C') return s('░', 'info');
      if (state === 'X') return s('·', 'muted');
      if (role === ' ') return s(' ');
      if (before !== ' ' && before !== role) return s('┃', 'strong');
      if (state === 'R') return s('▒', 'warn');
      if (state === 'E' || state === 'Q') return s('×', 'bad');
      return s('█', role === 'P' ? 'prefill' : role === 'D' ? 'decode' : 'muted');
    });
    return [...(width > shown.length ? [s(glyph.rule().repeat(width - shown.length), 'rule')] : []), ...merge(cells)];
  };

export function gauge(value: number, most: number, token: string): Row {
  const halves = Math.max(0, Math.min(24, Math.round((value / Math.max(1, most)) * 24)));
  const full = halves >> 1;
  if (plain()) return [s(`[${'='.repeat(Math.round(full * (10 / 12)))}${'-'.repeat(10 - Math.round(full * (10 / 12)))}] ${value}`)];
  return [s('━'.repeat(full) + (halves % 2 ? '╸' : ''), token), s('━'.repeat(12 - full - (halves % 2)), 'rule'), s(` ${value}`)];
}

export function pills(prefill: number, decode: number, short = false): Row {
  const label = (count: number, role: string) => (short ? `${count}${role[0]!.toUpperCase()}` : `${count} ${role}`);
  if (look.muted) return [s(`[${label(prefill, 'prefill')}][${label(decode, 'decode')}]`)];
  return [s(` ${label(prefill, 'prefill')} `, 'prefill_pill'), s(` ${label(decode, 'decode')} `, 'decode_pill')];
}

export const seconds = (value: number | null): string => (value === null ? '-' : value < 1 ? `${Math.round(value * 1000)}ms` : `${value.toFixed(2)}s`);
export const rate = (value: number | null): string => (value === null ? '-' : value.toLocaleString('en-US', {minimumFractionDigits: 1, maximumFractionDigits: 1}));

export const menu = (items: [label: string, note: string][], at: number): Row[] => {
  const width = Math.max(0, ...items.map(([label]) => stringWidth(label)));
  return items.map(([label, note], index) => [
    s(index === at ? glyph.cursor() : '  ', 'info'),
    ...pad([s(label, index === at ? 'chosen' : 'strong')], width + 2),
    s(note, 'muted'),
  ]);
};
export const rule = (width: number): Row => [s(glyph.rule().repeat(Math.max(0, width)), 'rule')];

export function wrap(text: string, token: string, width: number, most = 6): Row[] {
  const safeWidth = Math.max(12, width);
  const lines: string[] = [''];
  for (const word of text.split(/\s+/)) {
    const last = lines.at(-1)!;
    if (last && stringWidth(last) + 1 + stringWidth(word) > safeWidth) lines.push(word);
    else lines[lines.length - 1] = last ? `${last} ${word}` : word;
  }
  return lines.slice(0, most).map(line => [s(line, token)]);
}

export function hints(keys: [key: string, label: string][], width = Infinity): Row {
  const kept = [...keys];
  const text = () => kept.map(([key, label]) => `${key} ${label}`).join('  ');
  while (kept.length > 3 && stringWidth(text()) > width) kept.splice(-3, 1);
  return [s(text(), 'muted')];
}

function crop(row: Row, width: number): Row {
  let left = width;
  if (widthOf(row) <= width) return row;
  return row.flatMap(([text, token]): Row => {
    if (left <= 0) return [];
    const kept = clip(text, left);
    left -= kept === text ? stringWidth(text) : left;
    return [[kept, token]];
  });
}

export const inside = (rows: number) => Math.max(4, rows - 1) - 2;
export const across = (columns: number) => Math.max(0, columns - 4);
export const bodyRoom = (rows: number, topLines: number, compact = false, footLines = 2) =>
  inside(rows) - topLines - (compact ? 0 : 1) - footLines - 1;

export function Frame({path, top, body, foot, compact = false}: {path: string[]; top: Row[]; body: Row[]; foot: Row[]; compact?: boolean}) {
  const {columns, rows} = useWindowSize();
  const width = across(columns);
  const edge = (left: string, right: string, label: string): Row => {
    const text = stringWidth(label) + 4 > columns ? '' : label && ` ${label} `;
    const room = Math.max(0, columns - 2 - stringWidth(text));
    return [s(left + glyph.rule().repeat(room >> 1) + text + glyph.rule().repeat(room - (room >> 1)) + right, 'border')];
  };
  const corner = look.ascii ? ['+', '+', '+', '+'] : ['╭', '╮', '╰', '╯'];
  const room = inside(rows) - foot.length - 1;
  const upper = [...top, ...(top.length > 0 && !compact ? [rule(width)] : []), ...body].slice(0, Math.max(0, room));
  const gap: Row[] = Array.from({length: Math.max(0, room - upper.length)}, () => []);
  return (
    <Box flexDirection="column" width={columns} height={Math.max(4, rows - 1)}>
      <Line row={edge(corner[0]!, corner[1]!, path.join(` ${glyph.dot()} `))} />
      <Box flexDirection="column" flexGrow={1} overflow="hidden" borderStyle={look.ascii ? 'classic' : 'round'} borderTop={false} borderBottom={false} borderColor={look.tokens['border']?.color} paddingX={1}>
        <Lines rows={[...upper, ...gap, rule(width), ...foot].map(row => crop(row, width))} />
      </Box>
      <Line row={edge(corner[2]!, corner[3]!, '')} />
    </Box>
  );
}
