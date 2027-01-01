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
    {id: 'fleets', title: 'Fleets', note: 'watch', commands: [
      {name: 'fleet drain', summary: 'Take an engine out', runs: false, changes: false},
      {name: 'fleet reset', summary: 'Clear the figures', runs: true, changes: true},
    ]},
    {id: 'diagnose', title: 'Diagnose', note: 'checks', commands: [{name: 'doctor', summary: 'Check this computer', runs: true, changes: false}]},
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
  await ui.see(/2 need attention/);
  await ui.see(/2 of 3 fleets reachable/);
  await ui.see(/▸ a [\s\S]* b .*1 ejected[\s\S]* c .*unreachable/);
  await ui.see(/a +median +95th percentile +trend/);
  await ui.press(DOWN, DOWN);
  await ui.see(/▸ c  local  unreachable   for 12 s   refused/);
  ui.close();
});

test('n goes from problem to problem, and enter opens the fleet', async () => {
  const ui = await open(state(fleet('a'), sick('b'), fleet('c'), sick('d')));
  await ui.press('n');
  await ui.see(/▸ b /);
  await ui.press('n');
  await ui.see(/▸ d /);
  await ui.press('n', ENTER, 'n');
  await ui.see(/narwhal · b/);
  await ui.see(/▸ n2 /);
  await ui.press(ESC);
  await ui.see(/▸ b /);
  ui.close();
});

test('the chosen engine stays chosen when the list changes', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press(ENTER, DOWN);
  await ui.see(/▸ n2/);
  ui.deliver(state(fleet('a', {engines: [engine('n0', 'prefill'), engine('n1', 'prefill'), engine('n2', 'decode')]})));
  await pause();
  await ui.see(/▸ n2/);
  ui.close();
});

test('a fleet that stops while it is open says so', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press(ENTER);
  ui.deliver(state());
  await pause();
  await ui.see(/This fleet stopped/);
  ui.close();
});

test('with no fleet the app offers three ways to start', async () => {
  const ui = await open(state());
  await ui.see(/Start a fleet here[\s\S]*Connect to a fleet[\s\S]*Try the demo/);
  ui.close();
});

test('the splash covers the loading and any key ends it early', async () => {
  const ui = await open({type: 'state', searched: false, error: '', fleets: []}, {splashMs: 60_000, found: null});
  await pause(120);
  await ui.see(/<large>[\s\S]*<art>[\s\S]*Narwhal 1\.0[\s\S]*Looking for fleets/);
  assert.doesNotMatch(ui.text(), /No fleet|╭/);
  ui.deliver(state(fleet('a')));
  await pause();
  await ui.see(/1 fleet, 2 engines/);
  await ui.press('x');
  await ui.see(/1 fleet, 2 engines/);
  ui.deliver(areas);
  await pause();
  await ui.see(/╭[\s\S]*▸ a /);
  ui.close();
});

const real: Look['splash'] = JSON.parse(process.env['SPLASH_ART'] ?? '[]');
const plainText = (rows: [string, string][][]) => rows.map(row => row.map(([text]) => text).join('').trimEnd()).join('\n');

test('the narwhal swims in from outside the screen and ends in the pose of the logo', {skip: real.length === 0}, () => {
  const draw = swimmer(real);
  const frame = (time: number, columns = 80, rows = 23) => plainText(draw(posing(time, (columns - 25) * 2), columns, rows, 25, 3)).replaceAll('\u2800', ' ');
  const logo = plainText(real.map(row => [[' '.repeat(25), ''], ...row])).split('\n').map(line => line.trimEnd());
  assert.equal(frame(0).trim(), '');
  assert.deepEqual(frame(ARRIVED_MS).split('\n').slice(3, 3 + real.length), logo);
  const middle = frame(700).split('\n').map(line => line.length);
  assert.ok(Math.max(...middle) > 55, 'the body is not stretched');
  for (let time = 0; time <= ARRIVED_MS; time += 50) assert.equal(draw(posing(time, 10), 5, 2, 0, 0).length, 2);
});

test('the narwhal glides: no lurch, no pop, and nothing below the screen', {skip: real.length === 0}, () => {
  const draw = swimmer(real);
  const dots = (time: number) => {
    const found: [number, number][] = [];
    draw(posing(time, 110), 140, 43, 25, 3).forEach((row, line) =>
      [...row.map(([text]) => text).join('')].forEach((glyph, column) => {
        const mask = glyph.codePointAt(0)! - 0x2800;
        for (let bit = 0; bit < 8; bit++) if (mask > 0 && mask & (1 << bit)) found.push([column * 2 + (bit > 2 && bit !== 6 ? 1 : 0), line * 4 + (bit > 5 ? 3 : bit % 3)]);
      }),
    );
    return found;
  };
  const middle = (time: number) => {
    const all = dots(time);
    assert.ok(all.every(([, y]) => y < 23 * 4), `a dot is below 23 rows at ${time} ms`);
    return all.reduce((sum, [x]) => sum + x, 0) / all.length;
  };
  let last = middle(300);
  let speed = Infinity;
  for (let time = 360; time <= ARRIVED_MS; time += 60) {
    const now = middle(time);
    const moved = last - now;
    assert.ok(moved > -2, `it moves back ${-moved} dots at ${time} ms`);
    assert.ok(moved < speed + 3.5, `it speeds up from ${speed} to ${moved} dots at ${time} ms`);
    [last, speed] = [now, moved];
  }
  assert.ok(speed < 1, 'it still moves when it arrives');
});

test('the splash swims, then shows its text, and a key skips it', {skip: real.length === 0}, async () => {
  const greeting = {...hello, look: {...look, splash: real}};
  const ui = await open(state(fleet('a')), {columns: 100, rows: 30, splashMs: 60_000, greeting});
  await pause(500);
  await ui.see(/[\u2801-\u28ff]/);
  assert.doesNotMatch(ui.text(), /Disaggregated/);
  await pause(ARRIVED_MS);
  await ui.see(/Narwhal 1\.0[\s\S]*Disaggregated LLM inference[\s\S]*1 fleet, 2 engines/);
  assert.ok(ui.text().includes(real[5]!.map(([text]) => text).join('').trim()), 'the logo is not complete');
  ui.close();
  const other = await open(state(fleet('a')), {splashMs: 60_000, greeting});
  await other.press('x');
  await other.see(/▸ a /);
  other.close();
});

test('the splash ends by itself and never returns', async () => {
  const ui = await open(state(fleet('a')), {splashMs: 150});
  await ui.see(/Disaggregated LLM inference/);
  assert.doesNotMatch(ui.text(), /╭/);
  await pause(250);
  await ui.see(/▸ a /);
  await ui.press('/', ESC);
  assert.doesNotMatch(ui.text(), /Disaggregated/);
  ui.close();
});

test('the splash ends when the fleets cannot be listed', async () => {
  const ui = await open({type: 'state', searched: false, error: 'no registry', fleets: []});
  await ui.see(/Cannot list the fleets: no registry/);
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
  await ui.see(/Nothing matches/);
  await ui.press('\u007F', 'd', 'r', 'a', 'i', 'n', ENTER);
  await ui.see(/narwhal · fleets[\s\S]*▸ fleet drain/);
  ui.close();
  const hits = (text: string) => search(text, state(fleet('a')), areas.areas).map(hit => hit.label);
  assert.deepEqual(hits('a/n2'), ['a/n2']);
  assert.equal(hits('diagnose')[0], 'Diagnose');
  assert.equal(hits('').length, 9);
});

test('text pasted with a final newline opens the best match', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press('/', 'a/n2\r');
  await ui.see(/narwhal · a[\s\S]*▸ n2/);
  ui.close();
});

test('a command with required options explains itself and sends nothing', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press('/', 'd', 'r', 'a', 'i', 'n', ENTER, ENTER);
  await ui.see(/narwhal fleet drain needs options/);
  assert.deepEqual(ui.sent, [{type: 'ready'}]);
  ui.close();
});

test('a command runs by name and its failure is reported', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press('/', 'd', 'o', 'c', 't', 'o', 'r', ENTER, ENTER);
  await pause(100);
  assert.deepEqual(ui.sent.at(-1), {type: 'run', name: 'doctor'});
  ui.deliver({type: 'ran', name: 'doctor', status: 3});
  await pause(150);
  await ui.see(/narwhal doctor stopped with exit status 3/);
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
      await ui.see(new RegExp(`▸ fleet-${index}  local`));
      await ui.press(DOWN);
    }
    await ui.see(/Narwhal/);
    await ui.press(ENTER);
    await ui.see(/narwhal · fleet-12/);
    ui.close();
  });
}

test('80x24 shows six fleets, the figures and both footer lines', async () => {
  const ui = await open(state(...many(6)), {columns: 80, rows: 24});
  for (const part of [/Narwhal  6 of 6 fleets reachable/, /6 need attention/, / 1 Watch /, /fleet +roles +state/, /fleet-6 /, /median +95th percentile/, /output tokens per second/, /▸ fleet-1  local/, /q quit/]) await ui.see(part);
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
  await ui.see(/engine of a [\s\S]* n1 +prefill/);
  await ui.press(DOWN);
  await ui.see(/engine of b [\s\S]* n2 +decode .*ejected/);
  ui.close();
});

test('a tab asks for its rows, shows them and scrolls', async () => {
  const ui = await open(state(fleet('a')), {columns: 100, rows: 24});
  await ui.press(ENTER, '3');
  assert.deepEqual(ui.sent.at(-1), {type: 'view', fleet: '/runs/a', engine: 'n1', name: 'logs'});
  await ui.see(/Loading/);
  const rows = Array.from({length: 50}, (_, index): [string, string][] => [[`line ${index + 1}\u001B[2J`, '']]);
  ui.deliver({type: 'view', fleet: '/runs/a', engine: 'n2', name: 'logs', rows: [[['other engine', '']]]});
  await pause();
  assert.doesNotMatch(ui.text(), /other engine/);
  ui.deliver({type: 'view', fleet: '/runs/a', engine: 'n1', name: 'logs', rows});
  await pause();
  await ui.see(/line 50 /);
  await ui.press(UP);
  assert.doesNotMatch(ui.text(), /line 50 /);
  await ui.press('\u001B[H');
  await ui.see(/line 1 /);
  await ui.press(']');
  assert.deepEqual(ui.sent.at(-1), {type: 'view', fleet: '/runs/a', engine: 'n2', name: 'logs'});
  await ui.press(ESC);
  await ui.see(/ 1 Watch [\s\S]*▸ n2 /);
  ui.close();
});

test('ask hands the terminal to the chat of the chosen fleet', async () => {
  const ui = await open(state(fleet('a'), fleet('b', {reachable: false, trouble: 'unreachable'})));
  await ui.press(DOWN, '5');
  assert.deepEqual(ui.sent, [{type: 'ready'}]);
  await ui.press(UP, '5');
  await pause(100);
  assert.deepEqual(ui.sent.at(-1), {type: 'run', name: 'ask', fleet: '/runs/a'});
  ui.close();
});

test('the selection stays on its fleet when another one appears', async () => {
  const ui = await open(state(fleet('b'), fleet('c')));
  await ui.press(DOWN);
  ui.deliver(state(fleet('a'), fleet('b'), fleet('c')));
  await pause();
  await ui.see(/▸ c /);
  ui.close();
});

test('a fleet on another machine shows where it runs, and ask explains itself', async () => {
  const ui = await open(state(fleet('lab', {target: 'studio', reach: false})));
  await ui.see(/▸ lab  studio  live/);
  await ui.press('5');
  await ui.see(/To ask this fleet, open narwhal on studio/);
  assert.deepEqual(ui.sent, [{type: 'ready'}]);
  ui.close();
});

test('an engine action asks first, runs, and reports its result', async () => {
  const more = (...engines: Engine[]) => fleet('a', {engines: [engine('n1', 'prefill'), engine('n2', 'decode', 'ejected'), ...engines]});
  const ui = await open(state(more(engine('n3', 'prefill'))));
  await ui.press(ENTER, 'd');
  await ui.see(/Drain n1 of a\? It finishes its requests[\s\S]*enter yes  esc no/);
  ui.deliver(state(more()));
  await ui.see(/Drain n1 of a\? It is the only prefill engine\. Requests are refused until it returns/);
  await ui.press(DOWN, 'q', ESC);
  assert.deepEqual(ui.sent, [{type: 'ready'}]);
  await ui.see(/▸ n1 /);
  await ui.press('d', ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'act', action: 'drain', fleet: '/runs/a', engine: 'n1'});
  await ui.see(/Draining n1/);
  ui.deliver({type: 'acted', action: 'drain', fleet: '/runs/a', engine: 'n1', error: ''});
  await pause();
  await ui.see(/n1 is drained/);
  await ui.press(DOWN);
  await ui.see(/select engine/);
  await ui.press('d');
  assert.doesNotMatch(ui.text(), /Drain n2/);
  await ui.press('r', ENTER);
  ui.deliver({type: 'acted', action: 'restart', fleet: '/runs/a', engine: 'n2', error: 'no spare engine'});
  await pause();
  await ui.see(/Restart n2 failed: no spare engine/);
  ui.deliver({type: 'acted', action: 'restart', fleet: '/runs/a', engine: 'n2', error: `${'peers keep the memory '.repeat(12)}until the end`});
  await ui.see(/until the end/);
  ui.close();
});

test('the question names the engine that was chosen, also when the list changes', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press(ENTER, DOWN, 'r');
  ui.deliver(state(fleet('a', {engines: [engine('n0', 'prefill'), engine('n2', 'decode')]})));
  await pause();
  await ui.press(ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'act', action: 'restart', fleet: '/runs/a', engine: 'n2'});
  ui.close();
});

test('a fleet that this computer cannot change says where to do it', async () => {
  const ui = await open(state(fleet('lab', {target: 'studio', reach: false})));
  await ui.press(ENTER, 'd');
  await ui.see(/To change this fleet, open narwhal on studio/);
  assert.deepEqual(ui.sent, [{type: 'ready'}]);
  ui.close();
});

test('a stopped fleet needs no attention', async () => {
  const ui = await open(state(fleet('a'), fleet('b', {reachable: false, trouble: 'stopped', error: 'the fleet is stopped', silent_s: null, figures: null, engines: []})));
  assert.doesNotMatch(ui.text(), /attention/);
  await ui.press(DOWN);
  await ui.see(/▸ b  local  stopped   the fleet is stopped/);
  ui.close();
});

test('trend labels give seconds, not samples', async () => {
  const ui = await open(state(fleet('a', {step_s: 2})), {columns: 122, rows: 30});
  await ui.see(/trend, last 128 s/);
  ui.close();
});

test('a damaged list of saved fleets is named below the running ones', async () => {
  const ui = await open({...state(fleet('a')), error: 'cannot read the saved fleets'});
  await ui.see(/▸ a [\s\S]*cannot read the saved fleets/);
  ui.close();
});

test('the form saves a fleet under a suggested name and returns to it', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press('a', 'q', '\u007F', 'user@Studio:runs/dev', ENTER);
  await ui.see(/where +user@Studio:runs\/dev[\s\S]*▸ name +studio/);
  await ui.press(ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'save', name: 'studio', location: 'user@Studio:runs/dev'});
  ui.deliver({type: 'saved', name: 'studio', location: '', error: 'studio already names /x'});
  await pause();
  await ui.see(/studio already names \/x/);
  await ui.press('-2', ENTER);
  assert.deepEqual(ui.sent.at(-1), {type: 'save', name: '-2', location: 'user@Studio:runs/dev'});
  ui.deliver(state(fleet('a'), fleet('studio', {location: 'user@Studio:runs/dev'})));
  ui.deliver({type: 'saved', name: 'studio', location: 'user@Studio:runs/dev', error: ''});
  await pause();
  await ui.see(/▸ studio [\s\S]*studio is saved/);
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

test('with no fleet, enter starts one and the other areas stay reachable', async () => {
  const ui = await open(state());
  await ui.see(/Start a fleet here[\s\S]*Diagnose/);
  await ui.press(DOWN, DOWN, DOWN, ENTER);
  await ui.see(/narwhal · diagnose/);
  await ui.press(ESC, UP, UP, UP, ENTER);
  await pause(100);
  assert.deepEqual(ui.sent.at(-1), {type: 'run', name: 'start local'});
  ui.close();
});

test('two fleets with one name open their own pages', async () => {
  const ui = await open(state(fleet('dev', {location: '/one/dev'}), fleet('dev', {location: '/two/dev'})));
  await ui.press(DOWN, ENTER);
  await ui.see(/narwhal · dev/);
  ui.deliver(state(fleet('one/dev', {location: '/one/dev'}), fleet('two/dev', {location: '/two/dev'})));
  await pause();
  await ui.see(/narwhal · two\/dev/);
  ui.close();
});

test('keys that arrive together all count, across pages', async () => {
  const ui = await open(state(fleet('a'), fleet('b'), fleet('c'), fleet('d')));
  await ui.press(DOWN + DOWN);
  await ui.see(/▸ c /);
  await ui.press(ENTER + DOWN);
  await ui.see(/narwhal · c[\s\S]*▸ n2/);
  ui.close();
});

test('a command that changes a fleet runs on the second enter', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press('/', 'r', 'e', 's', 'e', 't', ENTER, ENTER);
  await ui.see(/narwhal fleet reset changes a fleet or this computer\. Press enter again/);
  await ui.press(UP, DOWN, ENTER);
  assert.deepEqual(ui.sent, [{type: 'ready'}]);
  await ui.press(ENTER);
  await pause(100);
  assert.deepEqual(ui.sent.at(-1), {type: 'run', name: 'fleet reset'});
  ui.deliver({type: 'ran', name: 'fleet reset', status: 130});
  await pause(150);
  await ui.see(/You stopped narwhal fleet reset/);
  ui.close();
});

test('text from a fleet cannot break a row or move the cursor', () => {
  assert.deepEqual(s('a\nb\u001B[2Jc\u001B]0;title\u0007d\u202Ee'), ['a bcd e', '']);
});

test('a fleet page names its command and the cause of a failure', async () => {
  const ui = await open(state(fleet('a', {reachable: false, trouble: 'token refused', silent_s: null, error: 'the router refused the control token'})));
  await ui.press(ENTER);
  await ui.see(/token refused/);
  await ui.see(/the router refused the control token/);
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
  const ui = await open(state(fleet('a', {engines: [{...engine('n1', 'prefill'), roles: 'DP'}, engine('n2', 'decode', 'ejected')]})), {greeting: {...hello, look: {tokens: {}, emblem: [], splash: [], ascii: true, muted: true}}});
  await ui.press(ENTER);
  await ui.see(/\[1 prefill\]\[1 decode\]/);
  await ui.see(/> n1 .*D\|/);
  await ui.see(/n2 .*ejected/);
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
