import assert from 'node:assert/strict';
import {EventEmitter} from 'node:events';
import {test} from 'node:test';
import {render} from 'ink';
import {App} from '../src/app.js';
import {against, bars, history, s, setLook, table, trend, widthOf} from '../src/draw.js';
import {search} from '../src/pages/find.js';
import {ARRIVED_MS, posing, swimmer} from '../src/swim.js';
import type {Areas, Engine, Fleet, Hello, Incoming, Look, Outgoing, State} from '../src/protocol.js';

const UP = '\u001B[A';
const DOWN = '\u001B[B';
const RIGHT = '\u001B[C';
const PGUP = '\u001B[5~';
const PGDN = '\u001B[6~';
const CTRL_U = '\u0015';
const TAB = '\t';
const ESC = '\u001B';
const ENTER = '\r';

const look: Look = {tokens: {ok: {color: 'green'}, prefill_pill: {backgroundColor: 'cyan'}}, emblem: [[['@@', 'logo_tusk']]], splash: [[['<large>', 'logo_body']], [['<art>', 'logo_body']]], ascii: false, muted: false};
const hello: Hello = {
  type: 'hello',
  protocol: 1,
  version: '1.0',
  look,
};
const areas: Areas = {
  type: 'areas',
  areas: [
    {id: 'fleets', title: 'Fleets', note: 'watch', place: {page: 'home'}, commands: [
      {name: 'fleet drain', summary: 'Take an engine out', runs: false, changes: false, place: {page: 'fleet', action: 'drain'}},
      {name: 'fleet reset', summary: 'Clear the figures', runs: true, changes: true, place: {page: 'fleet', action: 'reset'}},
    ]},
    {id: 'deploy', title: 'Deploy', note: 'start and roll', place: {page: 'deploy', section: 'setup'}, commands: [
      {name: 'deploy init', summary: 'Write a fleet file', runs: false, changes: false, place: {page: 'deploy', section: 'setup'}},
    ]},
    {id: 'measure', title: 'Measure', note: 'profiles and trials', place: {page: 'measure', form: 'what-if'}, commands: [
      {name: 'what-if', summary: 'Replay traces offline', runs: false, changes: false, place: {page: 'measure', form: 'what-if'}},
      {name: 'trial run', summary: 'Drive live traffic', runs: false, changes: true, place: {page: 'measure', form: 'trial run'}},
    ]},
    {id: 'diagnose', title: 'Diagnose', note: 'checks', place: {page: 'diagnose', form: 'doctor'}, commands: [
      {name: 'doctor', summary: 'Check this computer', runs: true, changes: false, place: {page: 'diagnose', form: 'doctor'}},
    ]},
  ],
};
const engine = (id: string, role: string, state = 'live'): Engine => ({id, role, requests: 2, state, roles: role === 'prefill' ? 'PP' : 'DD', states: 'LL'});
const spread = {p50: 0.1, p95: 0.2, series: [0.1, 0.2]};
const fleet = (name: string, over: Partial<Fleet> = {}): Fleet => ({
  name,
  location: `/runs/${name}`,
  address: 'http://127.0.0.1:18000',
  model: 'tiny',
  slots: 8,
  reachable: true,
  waiting: false,
  target: 'local',
  reach: true,
  step_s: 1,
  command: `narwhal dev watch --run /runs/${name}`,
  trouble: '',
  error: '',
  silent_s: 0,
  engines: [engine('n1', 'prefill'), engine('n2', 'decode')],
  figures: {ttft_s: spread, tpot_s: spread, requests_per_second: {value: 1, series: [1, 1]}, output_tokens_per_second: {value: 50, series: [40, 50]}},
  slo: {ttft_s: 0.5, tpot_s: 0.03},
  served: 10,
  ...over,
});
const state = (...fleets: Fleet[]): State => ({type: 'state', searched: true, error: '', fleets});

class Input extends EventEmitter {
  isTTY = true;
  #held: string[] = [];
  setEncoding() {}
  setRawMode() {}
  ref() {}
  unref() {}
  resume() {}
  pause() {}
  read() {
    return this.#held.shift() ?? null;
  }
  type(text: string) {
    this.#held.push(text);
    this.emit('readable');
  }
}
class Output extends EventEmitter {
  isTTY = true;
  last = '';
  constructor(
    public columns: number,
    public rows: number,
  ) {
    super();
  }
  write(text: string, ...rest: unknown[]) {
    if (/[╭+\u2801-\u28ff]|Narwhal/.test(text)) this.last = text;
    const done = rest.at(-1);
    if (typeof done === 'function') done();
    return true;
  }
}
const pause = (ms = 40) => new Promise(done => setTimeout(done, ms));

async function open(first: State, {columns = 120, rows = 40, greeting = hello, splashMs = 0, found = areas}: {columns?: number; rows?: number; greeting?: Hello; splashMs?: number; found?: Areas | null} = {}) {
  const stdin = new Input();
  const stdout = new Output(columns, rows);
  const sent: Outgoing[] = [];
  const times: number[] = [];
  let deliver: (message: Incoming) => void = () => {};
  let hangUp = () => {};
  const link = {listen: (handler: typeof deliver, closed: () => void) => ((deliver = handler), (hangUp = closed)), send: (message: Outgoing) => void sent.push(message)};
  const app = render(<App link={link} splashMs={splashMs} />, {stdin: stdin as never, stdout: stdout as never, stderr: stdout as never, debug: true, interactive: true, patchConsole: false, onRender: ({renderTime}) => times.push(renderTime)});
  const ended = app.waitUntilExit().then(
    () => 'closed',
    (error: Error) => error.message,
  );
  await pause();
  deliver(greeting);
  deliver(first);
  if (found) deliver(found);
  await pause();
  return {
    sent,
    times,
    ended,
    deliver,
    hangUp: () => hangUp(),
    text: () => stdout.last.replace(/\u001B\[[0-9;]*m/g, ''),
    async press(...keys: string[]) {
      for (const key of keys) {
        stdin.type(key);
        await pause();
      }
    },
    async see(expected: RegExp) {
      for (let wait = 0; wait < 60 && !expected.test(this.text()); wait++) await pause(50);
      assert.match(this.text(), expected);
    },
    close: () => app.unmount(),
  };
}

const sick = (name: string) => fleet(name, {engines: [engine('n1', 'prefill'), engine('n2', 'decode', 'ejected')]});

test('home lists fleets, the figures of the chosen one, and how many need attention', async () => {
  const ui = await open(state(fleet('a'), sick('b'), fleet('c', {reachable: false, trouble: 'unreachable', silent_s: 12, error: 'refused'})));
  assert.match(ui.text(), /2 need attention/);
  assert.match(ui.text(), /2 of 3 fleets reachable/);
  assert.match(ui.text(), /▸ a [\s\S]* b .*1 ejected[\s\S]* c .*unreachable/);
  assert.match(ui.text(), /a +median +95th percentile +trend/);
  await ui.press(DOWN, DOWN);
  assert.match(ui.text(), /▸ c  local  unreachable   for 12 s   refused/);
  ui.close();
});

test('n goes from problem to problem, and enter opens the fleet', async () => {
  const ui = await open(state(fleet('a'), sick('b'), fleet('c'), sick('d')));
  await ui.press('n');
  assert.match(ui.text(), /▸ b /);
  await ui.press('n');
  assert.match(ui.text(), /▸ d /);
  await ui.press('n', ENTER, 'n');
  assert.match(ui.text(), /narwhal · b/);
  assert.match(ui.text(), /▸ n2 /);
  await ui.press(ESC);
  assert.match(ui.text(), /▸ b /);
  ui.close();
});

test('the chosen engine stays chosen when the list changes', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press(ENTER, DOWN);
  assert.match(ui.text(), /▸ n2/);
  ui.deliver(state(fleet('a', {engines: [engine('n0', 'prefill'), engine('n1', 'prefill'), engine('n2', 'decode')]})));
  await pause();
  assert.match(ui.text(), /▸ n2/);
  ui.close();
});

test('a fleet that stops while it is open says so', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press(ENTER);
  ui.deliver(state());
  await pause();
  assert.match(ui.text(), /This fleet stopped/);
  ui.close();
});

test('with no fleet the app offers three ways to start', async () => {
  const ui = await open(state());
  assert.match(ui.text(), /Start a fleet here[\s\S]*Connect to a fleet[\s\S]*Try the demo/);
  ui.close();
});

test('the splash covers the loading and any key ends it early', async () => {
  const ui = await open({type: 'state', searched: false, error: '', fleets: []}, {splashMs: 60_000, found: null});
  await pause(120);
  assert.match(ui.text(), /<large>[\s\S]*<art>[\s\S]*Narwhal 1\.0[\s\S]*Looking for fleets/);
  assert.doesNotMatch(ui.text(), /No fleet|╭/);
  ui.deliver(state(fleet('a')));
  await pause();
  assert.match(ui.text(), /1 fleet, 2 engines/);
  await ui.press('x');
  assert.match(ui.text(), /1 fleet, 2 engines/);
  ui.deliver(areas);
  await pause();
  assert.match(ui.text(), /╭[\s\S]*▸ a /);
  ui.close();
});

const real: Look['splash'] = JSON.parse(process.env['SPLASH_ART'] ?? '[]');
const realHero: Look['splash'] = JSON.parse(process.env['HERO_ART'] ?? '[]');
const plainText = (rows: [string, string][][]) => rows.map(row => row.map(([text]) => text).join('').trimEnd()).join('\n');

test('the narwhal swims in from outside the screen and ends in the pose of the logo', {skip: real.length === 0}, () => {
  for (const mark of [real, ...(realHero.length > 0 ? [realHero] : [])]) {
    const draw = swimmer(mark);
    const columns = mark.length > 12 ? 110 : 80;
    const rows = mark.length > 12 ? 29 : 23;
    const left = mark.length > 12 ? 6 : 25;
    const width = Math.max(0, ...mark.map(widthOf));
    const frame = (time: number) => plainText(draw(posing(time, (columns - left) * 2 + Math.max(0, (width - 24) * 2)), columns, rows, left, 3)).replaceAll('\u2800', ' ');
    const logo = plainText(mark.map(row => [[' '.repeat(left), ''], ...row])).split('\n').map(line => line.trimEnd());
    assert.equal(frame(0).trim(), '');
    assert.deepEqual(frame(ARRIVED_MS).split('\n').slice(3, 3 + mark.length), logo);
    const middle = frame(700).split('\n').map(line => line.length);
    assert.ok(Math.max(...middle) > left + width, 'the body is not stretched');
    for (let time = 0; time <= ARRIVED_MS; time += 50) assert.equal(draw(posing(time, 10), 5, 2, 0, 0).length, 2);
  }
});

test('the narwhal glides: no lurch, no pop, and nothing below the screen', {skip: real.length === 0}, () => {
  for (const mark of [real, ...(realHero.length > 0 ? [realHero] : [])]) {
    const draw = swimmer(mark);
    const floor = mark.length > 12 ? 31 : 23;
    const dots = (time: number) => {
      const found: [number, number][] = [];
      draw(posing(time, 140), 160, 48, 25, 3).forEach((row, line) =>
        [...row.map(([text]) => text).join('')].forEach((glyph, column) => {
          const mask = glyph.codePointAt(0)! - 0x2800;
          for (let bit = 0; bit < 8; bit++) if (mask > 0 && mask & (1 << bit)) found.push([column * 2 + (bit > 2 && bit !== 6 ? 1 : 0), line * 4 + (bit > 5 ? 3 : bit % 3)]);
        }),
      );
      return found;
    };
    const middle = (time: number) => {
      const all = dots(time);
      assert.ok(all.every(([, y]) => y < floor * 4), `a dot is below ${floor} rows at ${time} ms`);
      return all.reduce((sum, [x]) => sum + x, 0) / all.length;
    };
    let last = middle(300);
    let speed = Infinity;
    for (let time = 360; time <= ARRIVED_MS; time += 60) {
      const now = middle(time);
      const moved = last - now;
      assert.ok(moved > -2, `it moves back ${-moved} dots at ${time} ms`);
      assert.ok(moved < speed + 4.5, `it speeds up from ${speed} to ${moved} dots at ${time} ms`);
      [last, speed] = [now, moved];
    }
    assert.ok(speed < 1.2, 'it still moves when it arrives');
  }
});

test('the splash swims, then shows its text, and a key skips it', {skip: real.length === 0}, async () => {
  const active = realHero.length > 0 ? realHero : real;
  const greeting = {...hello, look: {...look, splash: real, hero: realHero}};
  const ui = await open(state(fleet('a')), {columns: 116, rows: 34, splashMs: 60_000, greeting});
  await pause(500);
  assert.match(ui.text(), /[\u2801-\u28ff]/);
  assert.doesNotMatch(ui.text(), /ADAPTIVE DISAGGREGATED INFERENCE/);
  await pause(ARRIVED_MS);
  assert.match(ui.text(), /OPEN SOURCE · APACHE 2\.0[\s\S]*ADAPTIVE DISAGGREGATED INFERENCE[\s\S]*ON A ROLE-FREE FLEET[\s\S]*narwhal-inference\.com[\s\S]*Narwhal 1\.0  ·  1 fleet, 2 engines/);
  assert.match(ui.text(), /┌─+┐[\s\S]*▀{80,}/);
  assert.doesNotMatch(ui.text(), /╭/);
  assert.ok(ui.text().includes(active[5]!.map(([text]) => text).join('').trim()), 'the logo is not complete');
  ui.close();
  const other = await open(state(fleet('a')), {splashMs: 60_000, greeting});
  await other.press('x');
  assert.match(other.text(), /▸ a /);
  other.close();
});

test('the splash ends by itself and never returns', async () => {
  const ui = await open(state(fleet('a')), {splashMs: 150});
  assert.match(ui.text(), /ADAPTIVE DISAGGREGATED INFERENCE/);
  assert.doesNotMatch(ui.text(), /╭/);
  await pause(250);
  assert.match(ui.text(), /▸ a /);
  await ui.press('/', ESC);
  assert.doesNotMatch(ui.text(), /ADAPTIVE DISAGGREGATED INFERENCE/);
  ui.close();
});

test('the splash ends when the fleets cannot be listed', async () => {
  const ui = await open({type: 'state', searched: false, error: 'no registry', fleets: []});
  assert.match(ui.text(), /Cannot list the fleets: no registry/);
  ui.close();
});

for (const [columns, rows] of [
  [80, 24],
  [20, 6],
  [3, 3],
] as const) {
  test(`the splash fits ${columns}x${rows}`, async () => {
    const ui = await open(state(fleet('a')), {columns, rows, splashMs: 60_000});
    await pause(100);
    const lines = ui.text().split('\n');
    assert.ok(lines.length <= rows || rows < 5, `${lines.length} lines`);
    assert.ok(lines.every(line => widthOf([[line, '']]) <= columns), 'a line is too wide');
    ui.close();
  });
}

test('find reaches engines, areas and commands, and takes q as text', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press('/', 'q');
  assert.match(ui.text(), /Nothing matches/);
  await ui.press('\u007F', 'd', 'r', 'a', 'i', 'n', ENTER);
  assert.match(ui.text(), /narwhal · a[\s\S]*Select a target and press d to drain/);
  ui.close();
  const hits = (text: string) => search(text, state(fleet('a')), areas.areas).map(hit => hit.label);
  assert.deepEqual(hits('a/n2'), ['a/n2']);
  assert.equal(hits('diagnose')[0], 'Diagnose');
  assert.ok(hits('').includes('Settings'));
  assert.ok(hits('').includes('Keyboard reference'));
});

test('text pasted with a final newline opens the best match', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press('/', 'a/n2\r');
  assert.match(ui.text(), /narwhal · a[\s\S]*▸ n2/);
  ui.close();
});

test('find opens mapped form screens directly without dead-end prompts', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press('/', 'd', 'o', 'c', 't', 'o', 'r', ENTER);
  await ui.see(/narwhal · diagnose · doctor[\s\S]*\$ narwhal doctor/);
  assert.deepEqual(ui.sent, [{type: 'ready'}]);
  ui.close();
});

test('q closes the app, and so does the end of the Python process', async () => {
  const one = await open(state(fleet('a')));
  await one.press('q');
  assert.equal(await one.ended, 'closed');
  const two = await open(state(fleet('a')));
  two.hangUp();
  assert.equal(await Promise.race([two.ended, pause(2000).then(() => 'still open')]), 'closed');
});

test('another protocol version stops the app', async () => {
  const ui = await open(state(), {greeting: {...hello, protocol: 2}});
  assert.match(await ui.ended, /protocol 2 is not 1/);
});

for (const [columns, rows] of [
  [80, 24],
  [120, 40],
  [200, 60],
  [40, 12],
  [200, 12],
  [3, 3],
  [1, 1],
] as const) {
  test(`every page fits ${columns}x${rows}`, async () => {
    const engines = Array.from({length: 76}, (_, index) => engine(`n${index + 1}`, index % 4 ? 'prefill' : 'decode'));
    const ui = await open(state(...Array.from({length: 12}, (_, index) => fleet(`fleet-${index + 1}`, {engines}))), {columns, rows});
    const check = () => {
      const lines = ui.text().trimEnd().split('\n');
      if (rows < 4) return;
      assert.ok(lines.length <= rows, `${lines.length} lines`);
      assert.ok(lines.every(line => widthOf([[line, '']]) <= columns), 'a line is too wide');
      assert.match(lines.at(-1)!, /╯$/);
    };
    check();
    await ui.press(DOWN, ENTER);
    check();
    await ui.press('3');
    check();
    await ui.press('/');
    check();
    ui.close();
  });
}

const many = (count: number) => Array.from({length: count}, (_, index) => sick(`fleet-${index + 1}`));

for (const [columns, rows] of [
  [80, 24],
  [80, 18],
  [60, 14],
  [120, 24],
  [200, 60],
] as const) {
  test(`the selected row is on a screen of ${columns}x${rows} with 12 fleets`, async () => {
    const ui = await open(state(...many(12)), {columns, rows});
    const body = () => ui.text().split('\n').slice(0, -4);
    for (let index = 1; index <= 12; index++) {
      const marked = body().filter(line => line.includes('▸'));
      assert.equal(marked.length, 1, ui.text());
      assert.ok(marked[0]!.includes(`▸ fleet-${index} `), `fleet-${index} is not in\n${ui.text()}`);
      assert.match(ui.text(), new RegExp(`▸ fleet-${index}  local`));
      await ui.press(DOWN);
    }
    assert.match(ui.text(), /Narwhal/);
    await ui.press(ENTER);
    assert.match(ui.text(), /narwhal · fleet-12/);
    ui.close();
  });
}

test('80x24 shows six fleets, the figures and both footer lines', async () => {
  const ui = await open(state(...many(6)), {columns: 80, rows: 24});
  for (const part of [/Narwhal  6 of 6 fleets reachable/, /6 need attention/, / 1 Watch /, /fleet +roles +state/, /fleet-6 /, /median +95th percentile/, /output tokens per second/, /▸ fleet-1  local/, /q quit/]) assert.match(ui.text(), part);
  ui.close();
});

for (const [rows, height] of [
  [30, 1],
  [37, 2],
] as const) {
  test(`with ${rows} rows each trend is ${height} high and the screen is full`, async () => {
    const ui = await open(state(...many(6)), {columns: 122, rows});
    const lines = ui.text().split('\n');
    const at = (text: string) => lines.findIndex(line => line.includes(text));
    assert.equal(at('time per output token') - at('time to first token'), height);
    ui.close();
  });
}

test('a large terminal adds the engines of the chosen fleet', async () => {
  const ui = await open(state(fleet('a'), sick('b')), {columns: 200, rows: 60});
  assert.match(ui.text(), /engine of a [\s\S]* n1 +prefill/);
  await ui.press(DOWN);
  assert.match(ui.text(), /engine of b [\s\S]* n2 +decode .*ejected/);
  ui.close();
});

test('a tab asks for its rows, shows them and scrolls', async () => {
  const ui = await open(state(fleet('a')), {columns: 100, rows: 24});
  await ui.press(ENTER, '3');
  assert.deepEqual(ui.sent.at(-1), {type: 'view', fleet: '/runs/a', engine: 'n1', name: 'logs'});
  assert.match(ui.text(), /Loading/);
  const rows = Array.from({length: 50}, (_, index): [string, string][] => [[`line ${index + 1}\u001B[2J`, '']]);
  ui.deliver({type: 'view', fleet: '/runs/a', engine: 'n2', name: 'logs', rows: [[['other engine', '']]]});
  await pause();
  assert.doesNotMatch(ui.text(), /other engine/);
  ui.deliver({type: 'view', fleet: '/runs/a', engine: 'n1', name: 'logs', rows});
  await pause();
  assert.match(ui.text(), /line 50 /);
  await ui.press(UP);
  assert.doesNotMatch(ui.text(), /line 50 /);
  await ui.press('\u001B[H');
  assert.match(ui.text(), /line 1 /);
  await ui.press(']');
  assert.deepEqual(ui.sent.at(-1), {type: 'view', fleet: '/runs/a', engine: 'n2', name: 'logs'});
  await ui.press(ESC);
  assert.match(ui.text(), / 1 Watch [\s\S]*▸ n2 /);
  ui.close();
});

test('ask tab opens the Ink chat screen for reachable fleets and refuses unreachable ones', async () => {
  const ui = await open(state(fleet('a'), fleet('b', {reachable: false, trouble: 'unreachable'})));
  await ui.press(DOWN, '5');
  await ui.see(/The fleet does not answer/);
  assert.deepEqual(ui.sent, [{type: 'ready'}]);
  await ui.press(UP, '5');
  await ui.see(/narwhal · ask · chat[\s\S]*target a \(local\)/);
  ui.close();
});

test('the selection stays on its fleet when another one appears', async () => {
  const ui = await open(state(fleet('b'), fleet('c')));
  await ui.press(DOWN);
  ui.deliver(state(fleet('a'), fleet('b'), fleet('c')));
  await pause();
  assert.match(ui.text(), /▸ c /);
  ui.close();
});

test('a fleet on another machine shows where it runs and opens the Ask screen directly', async () => {
  const ui = await open(state(fleet('lab', {target: 'studio', reach: false})));
  await ui.see(/▸ lab  studio  live/);
  await ui.press('5');
  await ui.see(/narwhal · ask · chat[\s\S]*target lab \(studio\)/);
  assert.deepEqual(ui.sent, [{type: 'ready'}]);
  ui.close();
});

test('a stopped fleet needs no attention', async () => {
  const ui = await open(state(fleet('a'), fleet('b', {reachable: false, trouble: 'stopped', error: 'the fleet is stopped', silent_s: null, figures: null, engines: []})));
  assert.doesNotMatch(ui.text(), /attention/);
  await ui.press(DOWN);
  assert.match(ui.text(), /▸ b  local  stopped   the fleet is stopped/);
  ui.close();
});

test('trend labels give seconds, not samples', async () => {
  const ui = await open(state(fleet('a', {step_s: 2})), {columns: 122, rows: 30});
  assert.match(ui.text(), /trend, last 128 s/);
  ui.close();
});

test('a damaged list of saved fleets is named below the running ones', async () => {
  const ui = await open({...state(fleet('a')), error: 'cannot read the saved fleets'});
  assert.match(ui.text(), /▸ a [\s\S]*cannot read the saved fleets/);
  ui.close();
});

test('the form saves a fleet under a suggested name and returns to it', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press('a', 'q', '\u007F', 'user@Studio:runs/dev', ENTER);
  assert.match(ui.text(), /where +user@Studio:runs\/dev[\s\S]*▸ name +studio/);
  await ui.press(ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'save', name: 'studio', location: 'user@Studio:runs/dev'});
  ui.deliver({type: 'saved', name: 'studio', location: '', error: 'studio already names /x'});
  await pause();
  assert.match(ui.text(), /studio already names \/x/);
  await ui.press('-2', ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'save', name: '-2', location: 'user@Studio:runs/dev'});
  ui.deliver(state(fleet('a'), fleet('studio', {location: 'user@Studio:runs/dev'})));
  ui.deliver({type: 'saved', name: 'studio', location: 'user@Studio:runs/dev', error: ''});
  await pause();
  assert.match(ui.text(), /▸ studio [\s\S]*studio is saved/);
  ui.close();
});

for (const [where, name] of [
  ['/home/me/project/runs/dev', 'project'],
  ['/fleets/prod/narwhal-fleet.yaml', 'prod'],
  ['me@10.0.0.5:runs/dev', '10-0-0-5'],
] as const) {
  test(`the name suggested for ${where} is ${name}`, async () => {
    const ui = await open(state(fleet('a')));
    await ui.press('a', where, ENTER, ENTER);
    assert.deepEqual(ui.sent.at(-1), {type: 'save', name, location: where});
    ui.close();
  });
}

test('with no fleet, Start a fleet here shows dynamic template note and starts nothing until Start is selected', async () => {
  const customDefaults = {
    default_template: 'setup_default',
    served_name: 'qwen-test-0.5b',
    engine_count: 6,
    port_base: 8000,
    start_note: 'qwen-test-0.5b on 6 engines',
    templates: [{name: 'setup_default', model: 'qwen-test-0.5b', engines: 6, direct: true}],
    backends: [],
    default_backend: '',
    cards: [],
    workspace_cards: [],
    workspace_fleets: [],
    workspace_traces: [],
  };
  const ui = await open(state(), {greeting: {...hello, defaults: customDefaults}});
  assert.match(ui.text(), /Start a fleet here +qwen-test-0\.5b on 6 engines[\s\S]*Diagnose/);
  await ui.press(ENTER);
  await ui.see(/narwhal · deploy · setup[\s\S]*\$ narwhal deploy init --target local --template setup_default/);
  assert.deepEqual(ui.sent, [{type: 'ready'}]);
  await ui.press(ESC);
  await ui.see(/Start a fleet here/);
  ui.close();
});

test('two fleets with one name open their own pages', async () => {
  const ui = await open(state(fleet('dev', {location: '/one/dev'}), fleet('dev', {location: '/two/dev'})));
  await ui.press(DOWN, ENTER);
  assert.match(ui.text(), /narwhal · dev/);
  ui.deliver(state(fleet('one/dev', {location: '/one/dev'}), fleet('two/dev', {location: '/two/dev'})));
  await pause();
  assert.match(ui.text(), /narwhal · two\/dev/);
  ui.close();
});

test('keys that arrive together all count, across pages', async () => {
  const ui = await open(state(fleet('a'), fleet('b'), fleet('c'), fleet('d')));
  await ui.press(DOWN + DOWN);
  assert.match(ui.text(), /▸ c /);
  await ui.press(ENTER + DOWN);
  assert.match(ui.text(), /narwhal · c[\s\S]*▸ n2/);
  ui.close();
});

test('find routes fleet reset directly to the fleet screen with confirmation hint', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press('/', 'r', 'e', 's', 'e', 't', ENTER);
  await ui.see(/narwhal · a[\s\S]*Select a target and press R to reset/);
  assert.deepEqual(ui.sent, [{type: 'ready'}]);
  ui.close();
});

test('text from a fleet cannot break a row or move the cursor', () => {
  assert.deepEqual(s('a\nb\u001B[2Jc\u001B]0;title\u0007d\u202Ee'), ['a bcd e', '']);
});

test('a fleet page names its command and the cause of a failure', async () => {
  const ui = await open(state(fleet('a', {reachable: false, trouble: 'token refused', silent_s: null, error: 'the router refused the control token'})));
  await ui.press(ENTER);
  assert.match(ui.text(), /token refused/);
  assert.match(ui.text(), /the router refused the control token/);
  ui.close();
});

test('latency is colored against the SLO', () => {
  assert.deepEqual([0.1, 0.45, 0.6].map(value => against(value, 0.5)), ['ok', 'warn', 'bad']);
  assert.deepEqual([against(null, 0.5), against(1, null)], ['', '']);
});

test('a redraw of 76 engines in 200x60 takes less than 50 ms', async () => {
  const marks = {roles: 'P'.repeat(120) + 'D'.repeat(120), states: 'L'.repeat(240)};
  const engines = Array.from({length: 76}, (_, index) => ({...engine(`n${index + 1}`, index % 4 ? 'prefill' : 'decode'), ...marks}));
  const busy = () => state(fleet('a', {engines, served: Math.random()}));
  const ui = await open(busy(), {columns: 200, rows: 60});
  await ui.press(ENTER);
  ui.times.length = 0;
  for (let round = 0; round < 20; round++) {
    ui.deliver(busy());
    await pause(50);
  }
  const sorted = ui.times.toSorted((a, b) => a - b);
  assert.ok(sorted.length >= 15, `${sorted.length} redraws`);
  assert.ok(sorted[sorted.length >> 1]! < 50, `median ${sorted[sorted.length >> 1]} ms`);
  console.log(`median redraw ${sorted[sorted.length >> 1]!.toFixed(1)} ms`);
  ui.close();
});

test('without color or Unicode every state is still readable', async () => {
  const plainGreeting = {...hello, look: {tokens: {}, emblem: [], splash: [], hero: [], ascii: true, muted: true}};
  const splashUi = await open(state(fleet('a')), {splashMs: 60_000, greeting: plainGreeting});
  assert.match(splashUi.text(), /\+-+\+[\s\S]*\* OPEN SOURCE - APACHE 2\.0[\s\S]*N A R W H A L[\s\S]*ADAPTIVE DISAGGREGATED INFERENCE[\s\S]*\+===+\+/);
  assert.ok([...splashUi.text()].every(glyph => glyph.charCodeAt(0) < 128), 'a splash glyph is not ASCII');
  splashUi.close();
  const ui = await open(state(fleet('a', {engines: [{...engine('n1', 'prefill'), roles: 'DP'}, engine('n2', 'decode', 'ejected')]})), {greeting: plainGreeting});
  await ui.press(ENTER);
  assert.match(ui.text(), /\[1 prefill\]\[1 decode\]/);
  assert.match(ui.text(), /> n1 .*D\|/);
  assert.match(ui.text(), /n2 .*ejected/);
  assert.ok([...ui.text()].every(glyph => glyph.charCodeAt(0) < 128), 'a glyph is not ASCII');
  ui.close();
});

test('sparklines match the Python view', () => {
  setLook(look);
  const cases: {values: (number | null)[]; slo: number | null; ticks: string}[] = JSON.parse(process.env['SPARKLINE_CASES'] ?? '[]');
  for (const {values, slo, ticks} of cases) assert.equal(trend(values, slo), ticks, JSON.stringify({values, slo}));
});

test('trends start at zero, leave a gap above, and grow in rows', () => {
  setLook(look);
  assert.deepEqual(bars([1, null], 'ok')(4), [
    [
      ['▁▁', 'rule'],
      ['▇', 'ok'],
      ['▁', 'rule'],
    ],
  ]);
  assert.deepEqual(bars([1, 2], 'ok', {height: 2})(2), [[[' ', ''], ['▇', 'ok']], [['██', 'ok']]]);
  assert.deepEqual(bars([0.3, 0.6], 'ok', {slo: 0.5})(2)[0]!.map(([, token]) => token), ['ok', 'bad']);
  assert.deepEqual(bars([], 'ok', {height: 2})(0), [[], []]);
});

test('role history marks each switch and fills the column', () => {
  setLook(look);
  assert.deepEqual(history('DDP', 'LLL')(5), [
    ['──', 'rule'],
    ['██', 'decode'],
    ['┃', 'strong'],
  ]);
  assert.equal(widthOf(table([{name: 'a'}, {flex: true, name: 'b'}], [[[['x', '']], history('PP', 'LL')]], 20).at(-1)!), 20);
});

test('every placement action confirms with Cancel selected by default and reports full refusals', async () => {
  const mixed = fleet('a', {
    engines: [
      engine('n1', 'prefill', 'live'),
      engine('n2', 'decode', 'draining'),
      engine('n3', 'standby', 'cordoned'),
      engine('n4', '-', 'removed'),
      engine('n5', 'prefill', 'live'),
    ],
  });
  const ui = await open(state(mixed), {columns: 120, rows: 40});
  await ui.press(ENTER);
  await ui.see(/n next non-live/);

  await ui.press('d');
  await ui.see(/Drain n1 in a\?[\s\S]*Remaining live prefill engines: 1\.[\s\S]*\[▸ Cancel \]/);
  await ui.press(ENTER);
  assert.deepEqual(ui.sent, [{type: 'ready'}]);

  await ui.press('d', TAB, ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'act', action: 'drain', fleet: '/runs/a', engine: 'n1'});
  ui.deliver({type: 'acted', action: 'drain', fleet: '/runs/a', engine: 'n1', summary: 'drain n1: ok', error: ''});
  await ui.see(/drain n1: ok/);

  await ui.press('c', RIGHT, ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'act', action: 'cordon', fleet: '/runs/a', engine: 'n1'});
  ui.deliver({type: 'acted', action: 'cordon', fleet: '/runs/a', engine: 'n1', error: ''});
  await pause();

  await ui.press('x', RIGHT, ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'act', action: 'remove', fleet: '/runs/a', engine: 'n1'});
  const longReason = 'router refused removal because active prefill floor requires at least two engines in placement';
  ui.deliver({type: 'acted', action: 'remove', fleet: '/runs/a', engine: 'n1', error: longReason});
  await ui.see(/active prefill floor requires at least two engines in placement/);

  await ui.press('r', RIGHT, ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'act', action: 'restart', fleet: '/runs/a', engine: 'n1'});
  ui.deliver({type: 'acted', action: 'restart', fleet: '/runs/a', engine: 'n1', error: ''});
  await pause();

  await ui.press('n');
  await ui.see(/▸ n2 /);
  await ui.press('e', TAB, ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'act', action: 'readmit', fleet: '/runs/a', engine: 'n2'});
  ui.deliver({type: 'acted', action: 'readmit', fleet: '/runs/a', engine: 'n2', error: ''});
  await pause();

  await ui.press('n');
  await ui.see(/▸ n3 /);
  await ui.press('o', TAB, ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'act', action: 'restore', fleet: '/runs/a', engine: 'n3'});
  ui.deliver({type: 'acted', action: 'restore', fleet: '/runs/a', engine: 'n3', error: ''});
  await pause();

  await ui.press('n');
  await ui.see(/▸ n4 /);
  await ui.press('g', TAB, ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'act', action: 'join', fleet: '/runs/a', engine: 'n4'});
  ui.deliver({type: 'acted', action: 'join', fleet: '/runs/a', engine: 'n4', error: ''});
  await pause();

  await ui.press(UP, 'g', '/tmp/n6.json', ENTER);
  await ui.see(/Join entry \/tmp\/n6\.json in a\?[\s\S]*\[▸ Cancel \]/);
  await ui.press(TAB, ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'act', action: 'join', fleet: '/runs/a', engine: '', entry: '/tmp/n6.json'});
  ui.deliver({type: 'acted', action: 'join', fleet: '/runs/a', engine: '/tmp/n6.json', error: ''});
  await pause();

  await ui.press(DOWN, DOWN, DOWN);
  await ui.see(/▸ router /);
  await ui.press('r');
  await ui.see(/Restart router in a\? Single router without standby/);
  await ui.press(TAB, ENTER);
  assert.deepEqual(ui.sent.at(-1), {
    type: 'act',
    action: 'restart',
    fleet: '/runs/a',
    engine: 'router',
    allow_outage: true,
  });
  ui.deliver({type: 'acted', action: 'restart', fleet: '/runs/a', engine: 'router', error: ''});
  await pause();

  for (const [hotkey, expectedAction] of [
    ['W', 'drain'],
    ['R', 'reset'],
    ['O', 'restore'],
    ['A', 'autoscale'],
  ] as const) {
    await ui.press(hotkey, TAB, ENTER);
    assert.deepEqual(ui.sent.at(-1), {type: 'act', action: expectedAction, fleet: '/runs/a', engine: '@fleet'});
    ui.deliver({type: 'acted', action: expectedAction, fleet: '/runs/a', engine: 'fleet', error: ''});
    await pause();
  }
  ui.close();
});

test('76-engine navigation supports sort cycling, non-live jumping, details/logs, and Esc row retention', async () => {
  const engines = Array.from({length: 76}, (_, idx) => {
    const id = `n${idx + 1}`;
    const st = idx === 19 ? 'draining' : idx === 54 ? 'cordoned' : idx === 71 ? 'ejected' : 'live';
    const role = st === 'cordoned' ? 'standby' : idx % 3 === 0 ? 'decode' : 'prefill';
    return {...engine(id, role, st), requests: (idx * 7) % 11};
  });
  const events = [
    {fleet: 'a', kind: 'role_switch', engine: 'n12', detail: 'decode to prefill', age_s: 4},
    {fleet: 'a', kind: 'ejection', engine: 'n72', detail: 'ejected from placement', age_s: 11},
    {fleet: 'a', kind: 'drain', engine: 'n20', detail: 'draining requests', age_s: 19},
    {fleet: 'a', kind: 'takeover', engine: 'router-2', detail: 'lease epoch 4', age_s: 45},
  ];
  const ui = await open(state(fleet('a', {engines, events})), {columns: 120, rows: 40});
  await ui.press(ENTER);

  await ui.press('n');
  await ui.see(/▸ n20 +prefill[\s\S]*draining/);
  await ui.press('n');
  await ui.see(/▸ n55 +standby[\s\S]*cordoned/);
  await ui.press('n');
  await ui.see(/▸ n72 +prefill[\s\S]*ejected/);

  const beforeDetails = ui.text();
  await ui.press(ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'view', fleet: '/runs/a', engine: 'n72', name: 'details'});
  ui.deliver({type: 'view', fleet: '/runs/a', engine: 'n72', name: 'details', rows: [[['engine n72', 'strong']], [['state   ejected', 'bad']]]});
  await ui.see(/engine n72/);
  await ui.press(ESC);
  await ui.see(/▸ n72 /);
  assert.equal(
    ui.text().split('\n').findIndex(line => line.includes('▸ n72')),
    beforeDetails.split('\n').findIndex(line => line.includes('▸ n72')),
  );

  await ui.press('l');
  assert.deepEqual(ui.sent.at(-1), {type: 'view', fleet: '/runs/a', engine: 'n72', name: 'logs'});
  await ui.press(ESC);
  await ui.see(/▸ n72 /);

  await ui.press('s');
  await ui.see(/engine \(state\)/);
  await ui.see(/▸ n72 /);
  await ui.press('s');
  await ui.see(/engine \(requests\)/);
  await ui.press('s');
  await ui.see(/engine \(role\)/);
  await ui.press('s');
  assert.doesNotMatch(ui.text(), /engine \(/);

  await ui.press('7');
  await ui.see(/role switch[\s\S]*n12[\s\S]*4s ago/);
  await ui.see(/ejection[\s\S]*n72[\s\S]*11s ago/);
  await ui.see(/drain[\s\S]*n20[\s\S]*19s ago/);
  await ui.see(/takeover[\s\S]*router-2[\s\S]*45s ago/);
  await ui.press(ESC);
  await ui.see(/▸ n72 /);
  ui.close();
});

test('compact density fits 8 engines and all 3 chart figures in 80x24 and toggles with v', async () => {
  const eight = Array.from({length: 8}, (_, idx) => engine(`n${idx + 1}`, idx < 4 ? 'prefill' : 'decode'));
  const richFleet = fleet('a', {
    engines: eight,
    switch_frames: [1, 3],
    figures: {
      ttft_s: {p50: 0.12, p95: 0.35, series: [0.15, 0.22, 0.31, 0.35], p50_series: [0.09, 0.1, 0.11, 0.12]},
      tpot_s: {p50: 0.02, p95: 0.04, series: [0.02, 0.025, 0.035, 0.04], p50_series: [0.015, 0.018, 0.02, 0.02]},
      requests_per_second: {value: 14.2, series: [8, 10, 12, 14.2]},
      output_tokens_per_second: {value: 420.5, series: [250, 310, 390, 420.5]},
    },
  });
  const ui = await open(state(richFleet), {columns: 80, rows: 24});
  await ui.press(ENTER);

  for (let i = 1; i <= 8; i++) await ui.see(new RegExp(`\\bn${i}\\b`));
  for (const fig of [/time to first token/, /time per output token/, /requests per second/, /output tokens per second/]) {
    await ui.see(fig);
  }
  assert.doesNotMatch(ui.text(), /of \d+ targets/);

  await ui.press('6');
  await ui.see(/TTFT[\s\S]*SLO 500ms/);
  await ui.see(/TPOT[\s\S]*SLO 30ms \(OVER SLO\)/);
  await ui.see(/Throughput[\s\S]*tok\/s 420\.5/);
  await ui.see(/▲/);
  await ui.see(/now/);

  await ui.press('v');
  await ui.see(/Time to first token \(TTFT\)/);
  await ui.press('v');
  await ui.see(/TTFT  p50/);
  ui.close();
});

const LOOK_MODES: [name: string, look: Look][] = [
  ['dark', {theme: 'dark', tokens: {ok: {color: 'green'}, bad: {color: 'red'}, warn: {color: 'yellow'}, info: {color: 'cyan'}, prefill_pill: {backgroundColor: 'cyan'}}, emblem: [], splash: [], ascii: false, muted: false}],
  ['light', {theme: 'light', tokens: {ok: {color: '#15803d'}, bad: {color: '#b91c1c'}, warn: {color: '#b45309'}, info: {color: '#0369a1'}, prefill_pill: {backgroundColor: '#bae6fd'}}, emblem: [], splash: [], ascii: false, muted: false}],
  ['no_color', {theme: 'dark', tokens: {}, emblem: [], splash: [], ascii: false, muted: true}],
  ['ascii', {theme: 'dark', tokens: {}, emblem: [], splash: [], ascii: true, muted: true}],
];

for (const [columns, rows] of [
  [80, 24],
  [120, 40],
  [200, 60],
] as const) {
  for (const [modeName, modeLook] of LOOK_MODES) {
    test(`watch and charts render legibly at ${columns}x${rows} in ${modeName}`, async () => {
      const eight = Array.from({length: 8}, (_, idx) =>
        engine(`n${idx + 1}`, idx < 4 ? 'prefill' : 'decode', idx === 7 ? 'draining' : 'live'),
      );
      const sample = fleet('alpha', {
        engines: eight,
        switch_frames: [1, 2],
        figures: {
          ttft_s: {p50: 0.12, p95: 0.25, series: [0.12, 0.18, 0.22, 0.25], p50_series: [0.08, 0.1, 0.11, 0.12]},
          tpot_s: {p50: 0.02, p95: 0.045, series: [0.02, 0.03, 0.04, 0.045], p50_series: [0.015, 0.018, 0.019, 0.02]},
          requests_per_second: {value: 12.5, series: [6, 9, 11, 12.5]},
          output_tokens_per_second: {value: 360.0, series: [180, 240, 310, 360]},
        },
      });
      const ui = await open(state(sample), {columns, rows, greeting: {...hello, look: modeLook}});
      await ui.press(ENTER);

      const checkBounds = (screen: string) => {
        const lines = screen.trimEnd().split('\n');
        assert.ok(lines.length <= rows, `${modeName} ${columns}x${rows}: ${lines.length} lines`);
        assert.ok(lines.every(line => widthOf([[line, '']]) <= columns), `${modeName} ${columns}x${rows}: line too wide`);
        if (modeName === 'ascii') {
          assert.ok([...screen].every(ch => ch.charCodeAt(0) < 128), `non-ASCII glyph in ${screen}`);
        }
      };

      const watchText = ui.text();
      checkBounds(watchText);
      assert.match(watchText, /n1[\s\S]*n8[\s\S]*draining/);
      if (modeLook.muted) assert.match(watchText, /\[4 prefill\]\[4 decode\]/);

      await ui.press('6');
      const chartText = ui.text();
      checkBounds(chartText);
      assert.match(chartText, /TTFT/);
      assert.match(chartText, /TPOT/);
      assert.match(chartText, /Throughput/);
      assert.match(chartText, /OVER SLO/);
      assert.match(chartText, /now/);
      assert.match(chartText, modeName === 'ascii' ? /\^/ : /▲/);
      ui.close();
    });
  }
}

test('tools screen covers files, monitoring, persistent tunnels, host shells, and bundle preview/confirm', async () => {
  const ui = await open(state(fleet('a')), {columns: 120, rows: 40});
  await ui.press('8');
  await ui.see(/narwhal · tools · files/);

  await ui.press(DOWN, DOWN, ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'tool', tool: 'config_validate', params: {path: 'narwhal-fleet.yaml'}, fleet: '/runs/a'});
  ui.deliver({
    type: 'tool_result',
    tool: 'config_validate',
    ok: false,
    summary: '',
    error: 'Invalid fleet file',
    rows: [[['  line 14:5  unknown spec.engines key \'bogus\'', 'bad']]],
    data: {},
    tunnels: [],
  });
  await ui.see(/line 14:5/);

  await ui.press('2', DOWN, DOWN, ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'tool', tool: 'observe_status', params: {fleet_name: 'a'}, fleet: '/runs/a'});
  ui.deliver({
    type: 'tool_result',
    tool: 'observe_status',
    ok: true,
    summary: 'Monitoring running (Grafana http://127.0.0.1:3000)',
    error: '',
    rows: [[['Grafana URL       http://127.0.0.1:3000', 'info']]],
    data: {grafana_url: 'http://127.0.0.1:3000'},
    tunnels: [],
  });
  await ui.see(/http:\/\/127\.0\.0\.1:3000/);

  await ui.press('3', DOWN, DOWN, DOWN, ENTER);
  assert.equal((ui.sent.at(-1) as {type: string; tool?: string}).tool, 'tunnel_open');
  const activeTun = {
    id: 't1',
    target: 'ssh',
    service: 'router',
    local_port: 18080,
    local_url: 'http://127.0.0.1:18080',
    remote_port: 8000,
    remote_target: 'lab:127.0.0.1:8000',
    reassigned: true,
    active: true,
    status: 'reassigned from :8000',
  };
  ui.deliver({
    type: 'tool_result',
    tool: 'tunnel_open',
    ok: true,
    summary: 'Opened tunnel(s): http://127.0.0.1:18080',
    error: '',
    rows: [[['  [t1] router http://127.0.0.1:18080', 'ok']]],
    data: {},
    tunnels: [activeTun],
  });
  await ui.see(/1 active tunnel\(s\)/);
  await ui.press(ESC);
  await ui.see(/▸ a /);
  await ui.press('8');
  await ui.see(/Close t1 \(http:\/\/127\.0\.0\.1:18080\)/);

  await ui.press('4', DOWN, DOWN, DOWN, DOWN, ENTER);
  await pause(80);
  assert.equal((ui.sent.at(-1) as {type: string}).type, 'shell');
  ui.deliver({type: 'ran', name: 'ssh lab', status: 0});
  await pause(80);
  await ui.see(/narwhal · tools · shell/);

  await ui.press('5', DOWN, DOWN, DOWN, DOWN, ENTER);
  assert.equal((ui.sent.at(-1) as {tool?: string}).tool, 'bundle_preview');
  ui.deliver({
    type: 'tool_result',
    tool: 'bundle_preview',
    ok: true,
    summary: 'Preview ready: 6 source(s), 1 excluded, 3 redaction(s)',
    error: '',
    rows: [[['Sources  6 included, 1 excluded, 3 redaction(s) in local files', 'info']]],
    data: {},
    tunnels: [activeTun],
  });
  await ui.see(/3 redaction\(s\) in local files/);

  const countBefore = ui.sent.length;
  await ui.press(DOWN, ENTER);
  await ui.see(/Write redacted support bundle[\s\S]*\[▸ Cancel \]/);
  await ui.press(ENTER);
  assert.equal(ui.sent.length, countBefore);

  await ui.press(ENTER, TAB, ENTER);
  assert.equal((ui.sent.at(-1) as {tool?: string}).tool, 'bundle_collect');
  ui.close();
});

test('toggling bundle requests invalidates stale preview and requires a fresh preview before write confirmation', async () => {
  const ui = await open(state(fleet('a')), {columns: 120, rows: 40});
  await ui.press('8', '5', DOWN, DOWN, DOWN, DOWN, ENTER);
  assert.deepEqual(ui.sent.at(-1), {
    type: 'tool',
    tool: 'bundle_preview',
    params: {
      router: 'http://127.0.0.1:18000',
      out: './narwhal-bundle',
      run: '/runs/a',
      include_request_content: false,
    },
    fleet: '/runs/a',
  });
  ui.deliver({
    type: 'tool_result',
    tool: 'bundle_preview',
    ok: true,
    summary: 'Preview ready: 4 source(s), 1 excluded, 2 redaction(s)',
    error: '',
    rows: [[['Sources  4 included', 'ok']]],
    data: {},
    tunnels: [],
  });
  await ui.see(/4 included/);

  await ui.press(UP, ENTER);
  await ui.see(/\[x\] yes/);

  await ui.press(DOWN, DOWN, ENTER);
  assert.deepEqual(ui.sent.at(-1), {
    type: 'tool',
    tool: 'bundle_preview',
    params: {
      router: 'http://127.0.0.1:18000',
      out: './narwhal-bundle',
      run: '/runs/a',
      include_request_content: true,
    },
    fleet: '/runs/a',
  });
  assert.doesNotMatch(ui.text(), /Write redacted support bundle/);

  ui.deliver({
    type: 'tool_result',
    tool: 'bundle_preview',
    ok: true,
    summary: 'Preview ready: 5 source(s), 0 excluded, 2 redaction(s)',
    error: '',
    rows: [[['Sources  5 included', 'ok']]],
    data: {},
    tunnels: [],
  });
  await ui.see(/5 included/);

  await ui.press(ENTER);
  await ui.see(/Write redacted support bundle[\s\S]*\[▸ Cancel \]/);
  ui.close();
});

test('compact 80x24 charts preserve role-switch markers on every plot column', async () => {
  const series68 = Array.from({length: 68}, (_, idx) => 0.1 + (idx % 5) * 0.02);
  const sample = fleet('alpha', {
    switch_frames: [4],
    figures: {
      ttft_s: {p50: 0.12, p95: 0.2, series: series68, p50_series: series68},
      tpot_s: {p50: 0.02, p95: 0.025, series: series68.map(v => v * 0.1), p50_series: series68.map(v => v * 0.08)},
      requests_per_second: {value: 10, series: series68.map((_, i) => 5 + (i % 7))},
      output_tokens_per_second: {value: 300, series: series68.map((_, i) => 200 + i)},
    },
  });
  const ui = await open(state(sample), {columns: 80, rows: 24});
  await ui.press(ENTER, '6');
  const chartText = ui.text();
  const markerLines = chartText.split('\n').filter(line => line.includes('▲'));
  assert.equal(markerLines.length, 3, chartText);
  ui.close();
});

test('empty backend events array renders empty timeline without synthesizing 0s rows', async () => {
  const quiet = fleet('alpha', {
    engines: [
      engine('n1', 'prefill', 'live'),
      engine('n2', 'decode', 'draining'),
      engine('n3', 'decode', 'ejected'),
    ],
    events: [],
  });
  const ui = await open(state(quiet), {columns: 120, rows: 40});
  await ui.press(ENTER, '7');
  await ui.see(/No role switches, ejections, drains, or takeovers recorded/);
  assert.doesNotMatch(ui.text(), /0s ago/);
  ui.close();
});

test('tools tunnel passes kubernetes namespace and host shell formats non-zero ssh exit without narwhal prefix', async () => {
  const ui = await open(state(fleet('a')), {columns: 120, rows: 40});
  await ui.press('8', '3', DOWN, ENTER, '\u0015', 'narwhal-prod', ENTER, DOWN, DOWN, ENTER);
  assert.deepEqual(ui.sent.at(-1), {
    type: 'tool',
    tool: 'tunnel_open',
    params: {
      host: '',
      fleet_path: '',
      namespace: 'narwhal-prod',
      service: 'router',
      forward: '',
    },
    fleet: '/runs/a',
  });

  await ui.press('4', DOWN, DOWN, DOWN, DOWN, ENTER);
  await pause(80);
  ui.deliver({type: 'ran', name: 'ssh lab', status: 255});
  await pause(80);
  await ui.see(/ssh lab stopped with exit status 255/);
  assert.doesNotMatch(ui.text(), /narwhal ssh lab/);
  ui.close();
});

test('deploy screen previews plan, streams stage execution, and offers Resume when a stage fails', async () => {
  const ui = await open(state(), {columns: 120, rows: 40});
  await ui.press(ENTER);
  await ui.see(/narwhal · deploy · setup/);

  // Move to 'Plan stages' and press Enter -> nothing starts yet
  for (let i = 0; i < 10; i++) await ui.press(DOWN);
  await ui.press(ENTER);
  const sentPlan = ui.sent.at(-1) as {type: string; op: string; params: Record<string, unknown>};
  assert.equal(sentPlan.type, 'deploy');
  assert.equal(sentPlan.op, 'plan');
  assert.equal(sentPlan.params['target'], 'local');
  assert.equal(sentPlan.params['run'], 'runs/dev');
  assert.equal(sentPlan.params['template'], 'reference-v1.json');

  // Move down to 'Start local fleet (deploy run)' -> requires confirmation with Cancel selected by default
  await ui.press(DOWN, ENTER);
  await ui.see(/Start local fleet[\s\S]*\[▸ Cancel \]/);
  const beforeConfirm = ui.sent.length;
  await ui.press(ENTER);
  assert.equal(ui.sent.length, beforeConfirm);

  // Confirm Start -> jumps to Stages tab and sends deploy_run
  await ui.press(ENTER, TAB, ENTER);
  await ui.see(/narwhal · deploy · stages/);
  assert.equal((ui.sent.at(-1) as {type: string}).type, 'deploy_run');

  // Deliver failed stage with cause and stage log + can_resume
  ui.deliver({
    type: 'deploy_progress',
    running: false,
    ok: false,
    target: 'local',
    run: 'runs/dev',
    stages: [
      {stage: 'prepare', state: 'succeeded', detail: 'done'},
      {stage: 'engines', state: 'failed', detail: 'port 8101 busy'},
    ],
    current_stage: '',
    failed_stage: 'engines',
    failure_cause: 'stage engines failed: address 127.0.0.1:8101 already in use',
    stage_log: ['binding 127.0.0.1:8101', 'OSError: Address already in use'],
    can_resume: true,
    summary: 'Failed at engines',
  });
  await ui.see(/Resume from failed stage[\s\S]*address 127\.0\.0\.1:8101 already in use[\s\S]*OSError: Address already in use/);

  // Select 'Resume from failed stage' (cursor index 6 on Stages tab) and confirm
  for (let i = 0; i < 6; i++) await ui.press(DOWN);
  await ui.press(ENTER);
  await ui.see(/\[▸ Cancel \]/);
  await ui.press(TAB, ENTER);
  const resumed = ui.sent.at(-1) as {type: string; params: Record<string, unknown>};
  assert.equal(resumed.type, 'deploy_run');
  assert.equal(resumed.params['resume'], true);
  ui.close();
});

test('ask screen streams reasoning and reply tokens, cancels on Esc, and shows engines, TTFT, and cache share', async () => {
  const ui = await open(state(fleet('alpha')), {columns: 120, rows: 40});
  await ui.press('5');
  await ui.see(/narwhal · ask · chat/);

  // Type prompt and send
  await ui.press('Hello narwhal', ENTER);
  const sentAsk = ui.sent.at(-1) as {type: string; turn_id: string; fleet: string; messages: {role: string; content: string}[]};
  assert.equal(sentAsk.type, 'ask_send');
  assert.equal(sentAsk.fleet, '/runs/alpha');
  assert.deepEqual(sentAsk.messages, [{role: 'user', content: 'Hello narwhal'}]);

  ui.deliver({type: 'ask_chunk', turn_id: sentAsk.turn_id, kind: 'reasoning', text: 'checking KV cache'});
  ui.deliver({type: 'ask_chunk', turn_id: sentAsk.turn_id, kind: 'text', text: 'First chunk'});
  await ui.see(/streaming reply[\s\S]*First chunk/);

  // Cancel mid-stream with Esc
  await ui.press(ESC);
  assert.deepEqual(ui.sent.at(-1), {type: 'ask_cancel', turn_id: sentAsk.turn_id});
  ui.deliver({
    type: 'ask_done',
    turn_id: sentAsk.turn_id,
    cancelled: true,
    error: '',
    reply: 'First chunk',
    reasoning: 'checking KV cache',
    engines: {prefill: null, decode: null},
    ttft_s: null,
    tokens_per_second: null,
    output_tokens: null,
    reasoning_tokens: null,
    reasoning_seconds: null,
    cache_share: null,
    model: 'tiny',
    router: 'http://127.0.0.1:18000',
  });
  await ui.see(/\[cancelled\]/);

  // Second turn completes with engine placement, TTFT, and cache share
  await ui.press('Second turn', ENTER);
  const secondAsk = ui.sent.at(-1) as {turn_id: string};
  ui.deliver({
    type: 'ask_done',
    turn_id: secondAsk.turn_id,
    cancelled: false,
    error: '',
    reply: 'Disaggregated reply ready.',
    reasoning: 'thought step',
    engines: {prefill: 'n1', decode: 'n2'},
    ttft_s: 0.042,
    tokens_per_second: 88.4,
    output_tokens: 16,
    reasoning_tokens: 5,
    reasoning_seconds: 0.02,
    cache_share: '75% cached (96/128)',
    model: 'tiny',
    router: 'http://127.0.0.1:18000',
  });
  await ui.see(/Disaggregated reply ready\.[\s\S]*prefill n1 (?:→|->) decode n2[\s\S]*75% cached \(96\/128\)/);
  ui.close();
});

test('requests screen browses local and rotated journals, opens request details, and explains remote out-of-reach journals', async () => {
  const ui = await open(state(fleet('alpha'), fleet('remote-ssh', {location: 'ops@gpu1:runs/prod', target: 'ops@gpu1', reach: false})), {
    columns: 120,
    rows: 40,
  });
  await ui.press('J');
  await ui.see(/narwhal · requests · recent/);
  assert.deepEqual(ui.sent.at(-1), {type: 'journal_query', fleet: '/runs/alpha', filter: 'recent'});

  ui.deliver({
    type: 'journal_result',
    fleet: '/runs/alpha',
    mode: 'file',
    filter: 'recent',
    slow_ms: 2000,
    notice: '',
    files: ['journal.jsonl.1', 'journal.jsonl'],
    summary: {requests: 2, completed: 2, failed: 0, retried: 1, single_leg: 0, lending: 0},
    requests: [
      {
        rid: 'req-rotated-01',
        terminal: 'completed',
        prefill_iid: 'n1',
        decode_iid: 'n2',
        prefill_role: 'prefill',
        single_leg: false,
        lending: false,
        retried: true,
        attempts: 2,
        input_len: 512,
        output_len: 64,
        cached_tokens: 256,
        ttft_s: 0.11,
        tpot_s: 0.018,
        duration_s: 1.26,
        timings: {prefill_s: 0.09, handoff_s: 0.02, decode_s: 1.15},
        attempt_failures: [{phase: 'decode', iid: 'n3', reason: 'engine_reset'}],
        error: '',
      },
    ],
    router_figures: null,
  });
  await ui.see(/2 journal file\(s\)[\s\S]*req-rotated-01/);

  // Open single request detail view with Enter
  await ui.press(ENTER);
  await ui.see(/engines & placement[\s\S]*prefill_s[\s\S]*engine_reset/);
  await ui.press(ESC);
  await ui.see(/req-rotated-01/);

  // Switch fleet with 'f' to remote-ssh -> out-of-reach notice + router figures
  await ui.press('f');
  assert.deepEqual(ui.sent.at(-1), {type: 'journal_query', fleet: 'ops@gpu1:runs/prod', filter: 'recent'});
  ui.deliver({
    type: 'journal_result',
    fleet: 'ops@gpu1:runs/prod',
    mode: 'remote',
    filter: 'recent',
    slow_ms: 2000,
    notice: 'Request journal files live on ops@gpu1 and are out of direct local file reach. Showing live router figures instead.',
    remote_host: 'ops@gpu1',
    files: [],
    summary: null,
    requests: [],
    router_figures: {
      reachable: true,
      address: 'http://127.0.0.1:18000',
      target: 'ops@gpu1',
      model: 'tiny',
      served: 420,
      failed: 1,
      unserved: 0,
      attainment: 0.992,
      switches: 3,
      window_s: 30,
      ttft_p50: 0.08,
      ttft_p95: 0.19,
      tpot_p50: 0.015,
      tpot_p95: 0.024,
      requests_per_second: 14.0,
      output_tokens_per_second: 510.0,
    },
  });
  await ui.see(/out of direct local file reach[\s\S]*live router figures[\s\S]*420/);
  ui.close();
});

test('measure forms show exact CLI command, confirm before fleet load, and keep background jobs running across screens', async () => {
  const customDefaults = {
    default_template: 'setup_default',
    served_name: 'tiny',
    engine_count: 4,
    port_base: 8000,
    start_note: 'tiny on 4 engines',
    templates: [{name: 'setup_default', model: 'tiny', engines: 4, direct: true}],
    backends: [],
    default_backend: '',
    cards: [{slug: 'qwen2.5-7b-a100', label: 'Qwen 7B on A100', note: 'verified A100 card'}],
    workspace_cards: [],
    workspace_fleets: [],
    workspace_traces: [],
  };
  const ui = await open(state(fleet('alpha')), {
    columns: 120,
    rows: 40,
    greeting: {...hello, defaults: customDefaults},
  });
  // Open what-if via Find
  await ui.press('/', 'w', 'h', 'a', 't', '-', 'i', 'f', ENTER);
  await ui.see(/narwhal · measure · what-if[\s\S]*\$ narwhal what-if --card qwen2\.5-7b-a100/);

  // Switch to tab 3 ('trial run') -> puts load on a fleet -> requires confirmation with Cancel default
  await ui.press('3');
  await ui.see(/narwhal · measure · trial run[\s\S]*\$ narwhal trial run/);
  // Navigate to Run action at bottom of form
  for (let i = 0; i < 8; i++) await ui.press(DOWN);
  const sentBefore = ui.sent.length;
  await ui.press(ENTER);
  await ui.see(/sends live load to the fleet[\s\S]*\[▸ Cancel \]/);
  await ui.press(ENTER);
  assert.equal(ui.sent.length, sentBefore);

  // Confirm -> starts background job
  await ui.press(ENTER, TAB, ENTER);
  assert.equal((ui.sent.at(-1) as {type: string; form?: string}).form, 'trial run');
  ui.deliver({
    type: 'job_state',
    jobs: [
      {
        id: 'j1',
        form: 'trial run',
        command: 'narwhal trial run --base http://127.0.0.1:18000',
        state: 'running',
        status: 'running',
        exit_code: null,
        elapsed_s: 1.4,
        summary: '',
        error: '',
        rows: [],
        data: {},
      },
    ],
  });
  await ui.see(/Background jobs  \[j1 trial run: running 1\.4s\]/);

  // Navigate back to Home while job runs, deliver completion, reopen Measure and see finished output
  await ui.press(ESC);
  await ui.see(/▸ alpha /);
  ui.deliver({
    type: 'job_state',
    jobs: [
      {
        id: 'j1',
        form: 'trial run',
        command: 'narwhal trial run --base http://127.0.0.1:18000',
        state: 'done',
        status: 'succeeded',
        exit_code: 0,
        elapsed_s: 4.2,
        summary: 'trial run succeeded (4.2s)',
        error: '',
        rows: [[['attainment  99.4% across 120 requests', 'ok']]],
        data: {attainment: 0.994},
      },
    ],
    latest: {
      id: 'j1',
      form: 'trial run',
      command: 'narwhal trial run --base http://127.0.0.1:18000',
      state: 'done',
      status: 'succeeded',
      exit_code: 0,
      elapsed_s: 4.2,
      summary: 'trial run succeeded (4.2s)',
      error: '',
      rows: [[['attainment  99.4% across 120 requests', 'ok']]],
      data: {attainment: 0.994},
    },
  });
  await ui.see(/trial run succeeded/);
  await ui.press('/', 't', 'r', 'i', 'a', 'l', ' ', 'r', 'u', 'n', ENTER);
  await ui.see(/attainment  99\.4% across 120 requests/);
  ui.close();
});

test('settings screen saves preferences, shows CLI/env overrides, and keyboard reference opens on ?', async () => {
  const initialSettings = {
    path: '/tmp/xdg/narwhal/settings.json',
    saved: {theme: 'auto' as const, density: 'auto' as const, window_s: 30, default_fleet: 'beta'},
    effective: {theme: 'dark' as const, density: 'auto' as const, window_s: 30, default_fleet: 'beta'},
    overrides: {theme: 'CLI --theme / NARWHAL_THEME'},
  };
  const ui = await open(state(fleet('alpha'), fleet('beta')), {
    columns: 120,
    rows: 40,
    greeting: {...hello, settings: initialSettings},
  });
  // default_fleet 'beta' is selected initially on Home!
  await ui.see(/▸ beta  local/);

  // Open keyboard reference with '?' and close with '?'
  await ui.press('?');
  await ui.see(/Keyboard reference[\s\S]*open Find to jump/);
  await ui.press('?');
  await ui.see(/▸ beta  local/);

  // Open Settings with ','
  await ui.press(',');
  await ui.see(/Settings file  \/tmp\/xdg\/narwhal\/settings\.json[\s\S]*active: dark via CLI --theme \/ NARWHAL_THEME/);
  await ui.press(DOWN, ']');
  assert.deepEqual(ui.sent.at(-1), {type: 'settings_save', params: {density: 'comfortable'}});
  ui.close();
});

test('PgDn/PgUp scroll output below Deploy and Measure controls, SSH/K8s Start confirm, and CLI previews match backend', async () => {
  // 1. Deploy: PgDn scrolls output below controls without snapping back, and SSH/K8s Start require confirmation
  const ui = await open(state(), {columns: 100, rows: 22});
  await ui.press(ENTER);
  await ui.see(/narwhal · deploy · setup/);

  const longRows = Array.from({length: 25}, (_, i) => [[`output-line-${i + 1}`, ''] as [string, string]]);
  ui.deliver({
    type: 'deploy_result',
    op: 'plan',
    ok: true,
    summary: 'Plan ready',
    error: '',
    rows: longRows,
    data: {},
  });
  await pause();
  assert.doesNotMatch(ui.text(), /output-line-20/);
  await ui.press(PGDN, PGDN, PGDN, PGDN);
  await ui.see(/output-line-20/);
  await ui.press(PGUP, PGUP, PGUP, PGUP);
  await ui.see(/▸ target/);

  // Switch target to ssh -> Start prompts for confirmation with Cancel default
  await ui.press(ENTER);
  await ui.see(/target ssh/);
  for (let i = 0; i < 19; i++) await ui.press(DOWN);
  const beforeSshStart = ui.sent.length;
  await ui.press(ENTER);
  await ui.see(/Execute SSH deployment stages[\s\S]*\[▸ Cancel \]/);
  await ui.press(ENTER);
  assert.equal(ui.sent.length, beforeSshStart);

  // Switch target to kubernetes -> Start prompts for confirmation with Cancel default
  for (let i = 0; i < 19; i++) await ui.press(UP);
  await ui.press(ENTER);
  await ui.see(/target kubernetes/);
  for (let i = 0; i < 16; i++) await ui.press(DOWN);
  const beforeK8sStart = ui.sent.length;
  await ui.press(ENTER);
  await ui.see(/Apply narwhal-fleet\.yaml and run Kubernetes deployment stages\?[\s\S]*\[▸ Cancel \]/);
  await ui.press(ENTER);
  assert.equal(ui.sent.length, beforeK8sStart);
  ui.close();

  // 2. Measure: PgDn scrolls job output below controls, and what-if / trial run / profile sweep previews match backend
  const ui2 = await open(state(fleet('alpha')), {
    columns: 160,
    rows: 22,
    greeting: {
      ...hello,
      initial: {page: 'measure', form: 'what-if', preset: {card: 'c1', rate_scale: '2.5', fleet_out: 'out.yaml', target: 'ssh', html_out: 'rep.html'}},
    },
  });
  await ui2.press(PGDN);
  await ui2.see(/--rate-scale 2\.5[\s\S]*--fleet-out out\.yaml --target ssh --html-out[\s\S]*rep\.html/);
  ui2.deliver({
    type: 'job_state',
    jobs: [
      {
        id: 'j1',
        form: 'what-if',
        command: 'narwhal what-if',
        state: 'done',
        status: 'success',
        exit_code: 0,
        elapsed_s: 1.0,
        summary: 'done',
        error: '',
        rows: Array.from({length: 25}, (_, i) => [[`job-row-${i + 1}`, ''] as [string, string]]),
        data: {},
      },
    ],
  });
  await pause();
  assert.doesNotMatch(ui2.text(), /job-row-20/);
  await ui2.press(PGDN, PGDN, PGDN, PGDN);
  await ui2.see(/job-row-20/);

  // profile sweep repeats --only per engine
  await ui2.press('4');
  await ui2.see(/narwhal · measure · profile sweep/);
  await ui2.press(DOWN, DOWN, ENTER, 'e1, e2', ENTER);
  await ui2.see(/--only e1 --only e2/);

  // trial run omits blank optional flags when cleared
  await ui2.press('3');
  await ui2.see(/narwhal · measure · trial run/);
  await ui2.press(DOWN, DOWN, DOWN, ENTER, CTRL_U, ENTER);
  assert.doesNotMatch(ui2.text(), /--rate /);
  ui2.close();

  // 3. Ask Demo load on @endpoint previews --fleet instead of --run @endpoint
  const ui3 = await open(state(fleet('alpha')), {
    columns: 110,
    rows: 26,
    greeting: {
      ...hello,
      initial: {page: 'ask', fleet: '@endpoint', mode: 'demo', endpointFleets: ['alpha', 'beta']},
    },
  });
  await ui3.see(/narwhal dev demo --fleet alpha,beta/);
  assert.doesNotMatch(ui3.text(), /--run @endpoint/);
  ui3.close();
});
