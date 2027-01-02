import type {Row} from './draw.js';

export type Pose = {curl: (along: number) => number; turn: number; x: number; y: number; beat: number; phase: number};
type Dot = {x: number; y: number; token: string; s: number; n: number; part: 'head' | 'body' | 'tail'; belly: number; next: number[]};
type Point = [x: number, y: number];

const BITS = [
  [0x01, 0x02, 0x04, 0x40],
  [0x08, 0x10, 0x20, 0x80],
] as const;
const CENTER: Point = [20, 31];
const RADIUS = 20;
const NECK = -0.35;
const ROOT = 2.5;
const STRAIGHT = -0.019;
const BELLY: Point = [28, 31];
const BELLY_END = 44;
const BELLY_GAP = 6.5;
const STEPS = 48;

type Rig = {center: Point; radius: number; straight: number; belly: Point; bellyEnd: number; bellyGap: number; length: number};
function rig(art: Row[]): Rig {
  const scale = art.length > 0 ? art.length / 12 : 1;
  const center: Point = art.length === 18 ? [30, 46] : [Math.round(CENTER[0] * scale), Math.round(CENTER[1] * scale)];
  const radius = RADIUS * scale;
  const belly: Point = art.length === 18 ? [38, 51] : [Math.round(BELLY[0] * scale), Math.round(BELLY[1] * scale)];
  return {center, radius, straight: STRAIGHT / scale, belly, bellyEnd: BELLY_END * scale, bellyGap: BELLY_GAP * scale, length: (ROOT - NECK) * radius};
}

const at = ([x, y]: Point, angle: number, out: number): Point => [x + Math.cos(angle) * out, y + Math.sin(angle) * out];

function dots(art: Row[], shape = rig(art)): Dot[] {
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
          const [ox, oy] = [x - shape.center[0], y - shape.center[1]];
          const raw = Math.atan2(oy, ox);
          const angle = raw < -2.6 ? raw + 2 * Math.PI : raw;
          index.set(`${x},${y}`, found.length);
          const s = (angle - NECK) * shape.radius;
          const out = Math.hypot(ox, oy);
          found.push({x, y, token, s, n: out - shape.radius, part: angle < NECK ? 'head' : angle > ROOT ? 'tail' : 'body', belly: 0, next: []});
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
  const near = found.map((): number[] => []);
  found.forEach((dot, from) => dot.next.forEach(to => (near[from]!.push(to), near[to]!.push(from))));
  const line = [index.get(shape.belly.join(',')) ?? -1].filter(one => one >= 0);
  const seen = new Set(line);
  for (const one of line) {
    const dot = found[one]!;
    dot.belly = Math.max(0, Math.min(1, dot.s / shape.bellyEnd)) ** 2 * shape.bellyGap;
    for (const other of near[one]!) if (!seen.has(other)) line.push(other), seen.add(other);
  }
  return found;
}

const mean = (points: Point[]): Point => [points.reduce((sum, [x]) => sum + x, 0) / points.length, points.reduce((sum, [, y]) => sum + y, 0) / points.length];

export function swimmer(art: Row[]) {
  const shape = rig(art);
  const all = dots(art, shape);
  const neck = at(shape.center, NECK, shape.radius);
  const root = at(shape.center, ROOT, shape.radius);
  const full = 1 / shape.radius;
  const size = shape.length / STEPS;
  const middle = mean(all.map(({x, y}) => [x, y]));

  const place = ({curl, turn, x, y, beat, phase}: Pose): Point[] => {
    const spine: Point[] = [neck];
    const angles: number[] = [0];
    let angle = 0;
    for (let step = 1; step <= STEPS; step++) {
      const along = (step - 0.5) / STEPS;
      const wave = beat * Math.cos(along * 3.4 - phase) * (0.35 + 0.65 * along);
      const bend = (shape.straight + (full - shape.straight) * curl(along) + wave * full) * size;
      spine.push(at(spine[step - 1]!, NECK + Math.PI / 2 + angle + bend / 2, size));
      angle += bend;
      angles.push(angle);
    }
    const end = spine[STEPS]!;
    const sway = angle - full * shape.length;
    const [endCos, endSin] = [Math.cos(sway), Math.sin(sway)];
    const shaped = all.map((dot): Point => {
      if (dot.part === 'head') return [dot.x, dot.y];
      if (dot.part === 'tail') {
        const [dx, dy] = [dot.x - root[0], dot.y - root[1]];
        return [end[0] + dx * endCos - dy * endSin, end[1] + dx * endSin + dy * endCos];
      }
      const where = Math.max(0, Math.min(STEPS - 1e-6, dot.s / size));
      const step = Math.floor(where);
      const rest = where - step;
      const [base, after] = [spine[step]!, spine[step + 1]!];
      const turned = NECK + angles[step]! + (angles[step + 1]! - angles[step]!) * rest;
      return at([base[0] + (after[0] - base[0]) * rest, base[1] + (after[1] - base[1]) * rest], turned, dot.n + dot.belly * Math.max(0, 1 - curl(where / STEPS)));
    });
    const [cos, sin] = [Math.cos(turn), Math.sin(turn)];
    const turned = shaped.map(([px, py]): Point => [px * cos - py * sin, px * sin + py * cos]);
    const [cx, cy] = mean(turned);
    const [dx, dy] = [Math.round(middle[0] + x - cx), Math.round(middle[1] + y - cy)];
    return turned.map(([px, py]) => [px + dx, py + dy]);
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
    const placed = place(pose).map(([x, y]): Point => [x + left * 2, y + top * 4]);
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

const SWIM_MS = 1700;
const CURL_FROM_MS = 930;
const CURL_MS = 760;
const LAG_MS = 170;
const LEVEL = -0.62;
const BEAT = 0.5;
const BEATS_PER_S = 1.9;
const AHEAD = 36;
export const ARRIVED_MS = CURL_FROM_MS + CURL_MS + LAG_MS;

const ease = (time: number) => {
  const part = Math.max(0, Math.min(1, time / CURL_MS));
  return part ** 3 * (part * (part * 6 - 15) + 10);
};

export function posing(time: number, distance: number): Pose {
  const left = 1 - Math.max(0, Math.min(1, time / SWIM_MS));
  const since = time - CURL_FROM_MS;
  const loose = Math.max(0, 1 - ease(since));
  const phase = (time / 1000) * BEATS_PER_S * 2 * Math.PI;
  const far = (distance + AHEAD) * left ** 2.4;
  return {
    curl: along => ease(since - LAG_MS * (1 - along)),
    turn: LEVEL * (1 - ease(since - LAG_MS * 0.6)),
    x: far,
    y: 5 * left ** 2 + 1.2 * loose * Math.sin(phase),
    beat: BEAT * loose,
    phase,
  };
}

export const drawable = (art: Row[]) => dots(art).length > 0;
