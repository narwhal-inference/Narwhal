import assert from 'node:assert/strict';
import {EventEmitter} from 'node:events';
import {test} from 'node:test';
import {render} from 'ink';
import {App} from '../src/app.js';
import {against, history, s, setLook, spark, table, trend, widthOf} from '../src/draw.js';
import {search} from '../src/pages/find.js';
import type {Engine, Fleet, Hello, Incoming, Look, Outgoing, State} from '../src/protocol.js';

const UP = '\u001B[A';
const DOWN = '\u001B[B';
const ESC = '\u001B';
const ENTER = '\r';
const TAB = '\t';

const look: Look = {tokens: {ok: {color: 'green'}, prefill_pill: {backgroundColor: 'cyan'}}, emblem: [[['@@', 'logo_tusk']]], ascii: false, muted: false};
const hello: Hello = {
  type: 'hello',
  protocol: 1,
  version: '1.0',
  look,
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
    if (/[╭+]/.test(text)) this.last = text;
    const done = rest.at(-1);
    if (typeof done === 'function') done();
    return true;
  }
}
const pause = (ms = 40) => new Promise(done => setTimeout(done, ms));

async function open(first: State, {columns = 120, rows = 40, greeting = hello}: {columns?: number; rows?: number; greeting?: Hello} = {}) {
  const stdin = new Input();
  const stdout = new Output(columns, rows);
  const sent: Outgoing[] = [];
  const times: number[] = [];
  let deliver: (message: Incoming) => void = () => {};
  let hangUp = () => {};
  const link = {listen: (handler: typeof deliver, closed: () => void) => ((deliver = handler), (hangUp = closed)), send: (message: Outgoing) => void sent.push(message)};
  const app = render(<App link={link} />, {stdin: stdin as never, stdout: stdout as never, stderr: stdout as never, debug: true, interactive: true, patchConsole: false, onRender: ({renderTime}) => times.push(renderTime)});
  const ended = app.waitUntilExit().then(
    () => 'closed',
    (error: Error) => error.message,
  );
  await pause();
  deliver(greeting);
  deliver(first);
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
    close: () => app.unmount(),
  };
}

test('home lists fleets and what needs attention', async () => {
  const ui = await open(state(fleet('a'), fleet('b', {engines: [engine('n1', 'prefill'), engine('n2', 'decode', 'ejected')]}), fleet('c', {reachable: false, trouble: 'unreachable', silent_s: 12, error: 'refused'})));
  assert.match(ui.text(), /2 of 3 fleets reachable/);
  assert.match(ui.text(), /Needs attention[\s\S]*b\/n2 +ejected[\s\S]*c +unreachable for 12 s/);
  ui.close();
});

test('a problem opens its engine and escape returns to the same row', async () => {
  const ui = await open(state(fleet('a'), fleet('b', {engines: [engine('n1', 'prefill'), engine('n2', 'decode', 'ejected')]})));
  await ui.press(TAB, TAB, ENTER);
  assert.match(ui.text(), /narwhal · b/);
  assert.match(ui.text(), /▸ n2/);
  await ui.press(ESC);
  assert.match(ui.text(), /▸ b\/n2/);
  ui.close();
});

test('the chosen engine stays chosen when the list changes', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press(TAB, ENTER, DOWN);
  assert.match(ui.text(), /▸ n2/);
  ui.deliver(state(fleet('a', {engines: [engine('n0', 'prefill'), engine('n1', 'prefill'), engine('n2', 'decode')]})));
  await pause();
  assert.match(ui.text(), /▸ n2/);
  ui.close();
});

test('a fleet that stops while it is open says so', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press(TAB, ENTER);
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

test('before the first search the app does not claim that there is no fleet', async () => {
  const ui = await open({type: 'state', searched: false, error: '', fleets: []});
  assert.match(ui.text(), /Looking for fleets/);
  assert.doesNotMatch(ui.text(), /No fleet/);
  ui.close();
});

test('find reaches engines, areas and commands, and takes q as text', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press('/', 'q');
  assert.match(ui.text(), /Nothing matches/);
  await ui.press('\u007F', 'd', 'r', 'a', 'i', 'n', ENTER);
  assert.match(ui.text(), /narwhal · fleets[\s\S]*▸ fleet drain/);
  ui.close();
  const hits = (text: string) => search(text, state(fleet('a')), hello.areas).map(hit => hit.label);
  assert.deepEqual(hits('a/n2'), ['a/n2']);
  assert.equal(hits('diagnose')[0], 'Diagnose');
  assert.equal(hits('').length, 8);
});

test('text pasted with a final newline opens the best match', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press('/', 'a/n2\r');
  assert.match(ui.text(), /narwhal · a[\s\S]*▸ n2/);
  ui.close();
});

test('a command with required options explains itself and sends nothing', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press('/', 'd', 'r', 'a', 'i', 'n', ENTER, ENTER);
  assert.match(ui.text(), /narwhal fleet drain needs options/);
  assert.deepEqual(ui.sent, [{type: 'ready'}]);
  ui.close();
});

test('a command runs by name and its failure is reported', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press(DOWN, ENTER, ENTER);
  await pause(100);
  assert.deepEqual(ui.sent.at(-1), {type: 'run', name: 'doctor'});
  ui.deliver({type: 'ran', name: 'doctor', status: 3});
  await pause(150);
  assert.match(ui.text(), /narwhal doctor stopped with exit status 3/);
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
    await ui.press(TAB, UP, ENTER);
    check();
    await ui.press('/');
    check();
    ui.close();
  });
}

const hurt = (count: number) => Array.from({length: count}, (_, index) => fleet(`fleet-${index + 1}`, {engines: [engine('n1', 'prefill'), engine('n2', 'decode', 'ejected')]}));

for (const [columns, rows] of [
  [80, 24],
  [80, 18],
  [60, 14],
  [120, 24],
  [200, 60],
] as const) {
  test(`the selected row is on a screen of ${columns}x${rows} with 12 problems`, async () => {
    const ui = await open(state(...hurt(12)), {columns, rows});
    const marked = () => ui.text().split('\n').filter(line => line.includes('▸'));
    for (const part of ['fleets', 'problems']) {
      await ui.press(TAB);
      for (let index = 1; index <= 12; index++) {
        const label = part === 'fleets' ? `▸ fleet-${index} ` : `▸ fleet-${index}/n2 `;
        assert.equal(marked().length, 1, ui.text());
        assert.ok(marked()[0]!.includes(label), `${label} is not in\n${ui.text()}`);
        await ui.press(DOWN);
      }
    }
    assert.match(ui.text(), /Needs attention/);
    assert.match(ui.text(), /Narwhal/);
    await ui.press(ENTER);
    assert.match(ui.text(), /narwhal · fleet-12/);
    assert.match(ui.text(), /▸ n2/);
    ui.close();
  });
}

test('80x24 shows both lists with their headings and no broken row', async () => {
  const ui = await open(state(...hurt(12)), {columns: 80, rows: 24});
  for (const part of [/Narwhal  1\.0/, /0 of|12 of 12 fleets reachable/, /fleet +roles +state/, /Needs attention/, /Go to/, /1-\d+ of 12 fleets/, /1-\d+ of 12 problems/]) assert.match(ui.text(), part);
  for (const line of ui.text().split('\n').filter(one => one.includes('of 12 fleets '))) assert.doesNotMatch(line, /ejected/);
  ui.close();
});

test('the selection stays on its fleet when another one appears', async () => {
  const ui = await open(state(fleet('b'), fleet('c')));
  await ui.press(TAB, DOWN);
  ui.deliver(state(fleet('a'), fleet('b'), fleet('c')));
  await pause();
  assert.match(ui.text(), /▸ c /);
  ui.close();
});

test('a key meant for a fleet that stopped starts nothing', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press(TAB);
  ui.deliver(state());
  await pause();
  await ui.press(ENTER);
  assert.deepEqual(ui.sent, [{type: 'ready'}]);
  ui.close();
});

test('two fleets with one name open their own pages', async () => {
  const ui = await open(state(fleet('dev', {location: '/one/dev'}), fleet('dev', {location: '/two/dev'})));
  await ui.press(TAB, DOWN, ENTER);
  assert.match(ui.text(), /\/two\/dev/);
  ui.deliver(state(fleet('one/dev', {location: '/one/dev'}), fleet('two/dev', {location: '/two/dev'})));
  await pause();
  assert.match(ui.text(), /narwhal · two\/dev/);
  ui.close();
});

test('keys that arrive together all count, across pages', async () => {
  const ui = await open(state(fleet('a'), fleet('b'), fleet('c'), fleet('d')));
  await ui.press(TAB + DOWN + DOWN);
  assert.match(ui.text(), /▸ c /);
  await ui.press(ENTER + DOWN);
  assert.match(ui.text(), /narwhal · c[\s\S]*▸ n2/);
  ui.close();
});

test('a command that changes a fleet runs on the second enter', async () => {
  const ui = await open(state(fleet('a')));
  await ui.press('/', 'r', 'e', 's', 'e', 't', ENTER, ENTER);
  assert.match(ui.text(), /narwhal fleet reset changes a fleet or this computer\. Press enter again/);
  await ui.press(UP, DOWN, ENTER);
  assert.deepEqual(ui.sent, [{type: 'ready'}]);
  await ui.press(ENTER);
  await pause(100);
  assert.deepEqual(ui.sent.at(-1), {type: 'run', name: 'fleet reset'});
  ui.deliver({type: 'ran', name: 'fleet reset', status: 130});
  await pause(150);
  assert.match(ui.text(), /You stopped narwhal fleet reset/);
  ui.close();
});

test('text from a fleet cannot break a row or move the cursor', () => {
  assert.deepEqual(s('a\nb\u001B[2Jc\u001B]0;title\u0007d\u202Ee'), ['a bcd e', '']);
});

test('a fleet page names its command and the cause of a failure', async () => {
  const ui = await open(state(fleet('a', {reachable: false, trouble: 'token refused', silent_s: null, error: 'the router refused the control token'})));
  await ui.press(TAB, ENTER);
  assert.match(ui.text(), /token refused: the router refused the control token/);
  assert.match(ui.text(), /narwhal dev watch --run \/runs\/a/);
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
  await ui.press(TAB, ENTER);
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
  const ui = await open(state(fleet('a', {engines: [{...engine('n1', 'prefill'), roles: 'DP'}, engine('n2', 'decode', 'ejected')]})), {greeting: {...hello, look: {tokens: {}, emblem: [], ascii: true, muted: true}}});
  await ui.press(TAB, ENTER);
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
  assert.deepEqual(spark([1, null], 'ok')(4), [
    ['▁▁', 'rule'],
    ['▄', 'ok'],
    ['▁', 'rule'],
  ]);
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
