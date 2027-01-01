import type {Row} from './draw.js';

export type Pose = {curl: number; turn: number; x: number; y: number; beat: number; phase: number};
type Dot = {x: number; y: number; token: string; s: number; n: number; part: 'head' | 'body' | 'tail'; next: number[]};
type Point = [x: number, y: number];

const BITS = [
  [0x01, 0x02, 0x04, 0x40],
  [0x08, 0x10, 0x20, 0x80],
] as const;
const CENTER: Point = [20, 31];
const RADIUS = 20;
const NECK = -0.35;
const ROOT = 2.5;
const STRAIGHT = -0.016;
const STEPS = 48;
const LENGTH = (ROOT - NECK) * RADIUS;

const at = ([x, y]: Point, angle: number, out: number): Point => [x + Math.cos(angle) * out, y + Math.sin(angle) * out];

function dots(art: Row[]): Dot[] {
  const found: Dot[] = [];
  const index = new Map<string, number>();
  art.forEach((row, line) => {
    const cells = row.flatMap(([text, token]) => [...text].map(glyph => [glyph, token] as const));
    cells.forEach(([glyph, token], column) => {
      const mask = glyph.codePointAt(0)! - 0x2800;
      if (mask <= 0 || mask > 0xff) return;
      BITS.forEach((side, dx) =>
        side.forEach((bit, dy) => {
          if (!(mask & bit)) return;
          const [x, y] = [column * 2 + dx, line * 4 + dy];
          const [ox, oy] = [x - CENTER[0], y - CENTER[1]];
          const raw = Math.atan2(oy, ox);
          const angle = raw < -2.6 ? raw + 2 * Math.PI : raw;
          index.set(`${x},${y}`, found.length);
          found.push({x, y, token, s: (angle - NECK) * RADIUS, n: Math.hypot(ox, oy) - RADIUS, part: angle < NECK ? 'head' : angle > ROOT ? 'tail' : 'body', next: []});
        }),
      );
    });
  });
  for (const dot of found) {
    for (const [dx, dy] of [[1, 0], [0, 1], [1, 1], [-1, 1]] as const) {
      const near = index.get(`${dot.x + dx},${dot.y + dy}`);
      if (near !== undefined) dot.next.push(near);
    }
  }
  return found;
}

export function swimmer(art: Row[]) {
  const all = dots(art);
  const neck = at(CENTER, NECK, RADIUS);
  const root = at(CENTER, ROOT, RADIUS);
  const full = 1 / RADIUS;

  const place = ({curl, turn, beat, phase}: Pose): Point[] => {
    const spine: Point[] = [neck];
    const angles: number[] = [0];
    const bend = (s: number) => (STRAIGHT + (full - STRAIGHT) * curl) * s + beat * (s / LENGTH) * Math.sin((s / LENGTH) * 4 - phase);
    for (let step = 1; step <= STEPS; step++) {
      const s = (step / STEPS) * LENGTH;
      const along = NECK + Math.PI / 2 + bend(s - LENGTH / STEPS / 2);
      spine.push(at(spine[step - 1]!, along, LENGTH / STEPS));
      angles.push(bend(s));
    }
    const end = spine[STEPS]!;
    const sway = angles[STEPS]! - full * LENGTH;
    const placed = all.map((dot): Point => {
      if (dot.part === 'head') return [dot.x, dot.y];
      if (dot.part === 'tail') {
        const [x, y] = [dot.x - root[0], dot.y - root[1]];
        return [end[0] + x * Math.cos(sway) - y * Math.sin(sway), end[1] + x * Math.sin(sway) + y * Math.cos(sway)];
      }
      const step = Math.max(0, Math.min(STEPS - 1, Math.floor((dot.s / LENGTH) * STEPS)));
      const part = (dot.s / LENGTH) * STEPS - step;
      const base = spine[step]!;
      const after = spine[step + 1]!;
      const angle = NECK + angles[step]! + (angles[step + 1]! - angles[step]!) * part;
      return at([base[0] + (after[0] - base[0]) * part, base[1] + (after[1] - base[1]) * part], angle, dot.n);
    });
    const [cos, sin] = [Math.cos(turn), Math.sin(turn)];
    return placed.map(([x, y]) => [neck[0] + (x - neck[0]) * cos - (y - neck[1]) * sin, neck[1] + (x - neck[0]) * sin + (y - neck[1]) * cos]);
  };

  return (pose: Pose, columns: number, rows: number, left: number, top: number): Row[] => {
    const masks = new Uint8Array(columns * rows);
    const tokens: string[] = new Array(columns * rows).fill('');
    const mark = (x: number, y: number, token: string) => {
      const [px, py] = [Math.round(x), Math.round(y)];
      const [column, row] = [px >> 1, py >> 2];
      if (column < 0 || column >= columns || row < 0 || row >= rows) return;
      masks[row * columns + column]! |= BITS[px & 1]![py & 3]!;
      tokens[row * columns + column] ||= token;
    };
    const placed = place(pose).map(([x, y]): Point => [x + pose.x + left * 2, y + pose.y + top * 4]);
    all.forEach((dot, index) => {
      const [x, y] = placed[index]!;
      mark(x, y, dot.token);
      for (const near of dot.next) {
        const [tx, ty] = placed[near]!;
        const steps = Math.min(8, Math.ceil(Math.max(Math.abs(tx - x), Math.abs(ty - y)) - 0.1));
        for (let step = 1; step < steps; step++) mark(x + ((tx - x) * step) / steps, y + ((ty - y) * step) / steps, dot.token);
      }
    });
    return Array.from({length: rows}, (_, row) => {
      const line: Row = [];
      for (let column = 0; column < columns; column++) {
        const mask = masks[row * columns + column]!;
        const [text, token] = mask ? [String.fromCharCode(0x2800 + mask), tokens[row * columns + column]!] : [' ', ''];
        const last = line.at(-1);
        if (last && (last[1] === token || !mask)) last[0] += text;
        else line.push([text, token]);
      }
      return line;
    });
  };
}

const SWIM_MS = 1300;
const CURL_FROM_MS = 1000;
const CURL_MS = 650;
const LEVEL = -0.8;
const BEAT = 0.45;
const BEATS_PER_S = 2.2;
const BOB = 2.5;
const NOSE = 12;
export const ARRIVED_MS = CURL_FROM_MS + CURL_MS;

const part = (time: number, from: number, length: number) => Math.max(0, Math.min(1, (time - from) / length));

export function posing(time: number, distance: number): Pose {
  const left = 1 - part(time, 0, SWIM_MS);
  const back = part(time, CURL_FROM_MS, CURL_MS) - 1;
  const curl = 1 + 2.2 * back ** 3 + 1.2 * back ** 2;
  const loose = Math.max(0, 1 - curl);
  const phase = (time / 1000) * BEATS_PER_S * 2 * Math.PI;
  return {curl, turn: LEVEL * (1 - curl), x: (distance + NOSE) * left ** 2, y: BOB * loose * Math.sin(phase / 2), beat: BEAT * loose, phase};
}

export const drawable = (art: Row[]) => dots(art).length > 0;
