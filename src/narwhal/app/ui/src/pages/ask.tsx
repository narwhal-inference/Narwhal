import {useWindowSize} from 'ink';
import {useEffect, useReducer} from 'react';
import {across, bodyRoom, extent, Frame, glyph, hints, type Row, s, seconds, wrap} from '../draw.js';
import {clamp, isCompact, type PageProps, usePress} from '../nav.js';

const MODES = ['Chat', 'Demo load'] as const;
type ModeIdx = 0 | 1;

type AskMemory = {
  mode: ModeIdx;
  target: string;
  draft: string;
  maxTokens: number;
  expandReasoning: boolean;
  scroll: number;
  demoCursor: number;
  demoEditing: boolean;
  demoSeconds: string;
  demoConcurrency: string;
  confirmDemo: 'cancel' | 'confirm' | null;
  autoStarted: boolean;
};

function modeTabs(active: ModeIdx): Row {
  return MODES.flatMap((name, idx): Row => {
    const gap = s(idx === 0 ? '' : '  ');
    return idx === active
      ? [gap, s(` ${idx + 1} ${name} `, 'prefill_pill')]
      : [gap, s(`${idx + 1}`, 'keycap'), s(` ${name}`, 'muted')];
  });
}

export function Ask(props: PageProps<'ask'>) {
  const {
    place,
    state,
    status,
    refused,
    density,
    toggleDensity,
    back,
    chatTurns,
    sendAsk,
    cancelAsk,
    clearChat,
    demoStatus,
    link,
    memory,
  } = props;
  const {columns, rows} = useWindowSize();
  const width = across(columns);
  const compact = isCompact(density, columns, rows);
  const [, redraw] = useReducer((c: number) => c + 1, 0);

  const targets: {id: string; label: string}[] = [
    ...state.fleets.map(f => ({id: f.location, label: `${f.name} (${f.target})`})),
    {id: '@endpoint', label: 'multi-fleet endpoint (127.0.0.1:8080)'},
  ];
  const initialTarget =
    place.fleet && targets.some(t => t.id === place.fleet)
      ? place.fleet
      : state.fleets[0]?.location ?? '@endpoint';

  const held = (memory['ask:state'] ??= {
    mode: place.mode === 'demo' ? 1 : 0,
    target: initialTarget,
    draft: '',
    maxTokens: place.maxTokens ?? 256,
    expandReasoning: false,
    scroll: 0,
    demoCursor: 0,
    demoEditing: false,
    demoSeconds: String(place.demoSeconds ?? 30),
    demoConcurrency: String(place.demoConcurrency ?? 8),
    confirmDemo: null,
    autoStarted: false,
  } satisfies AskMemory) as AskMemory;

  useEffect(() => {
    if (place.mode) held.mode = place.mode === 'demo' ? 1 : 0;
    if (place.fleet) held.target = place.fleet;
    if (place.maxTokens) held.maxTokens = place.maxTokens;
    if (place.autoStartDemo && !held.autoStarted) {
      held.autoStarted = true;
      link.send({
        type: 'demo_start',
        fleet: held.target,
        phase_seconds: Number(held.demoSeconds) || 30,
        concurrency: Number(held.demoConcurrency) || 8,
      });
    }
    redraw();
  }, [place.mode, place.fleet, place.maxTokens, place.autoStartDemo, link]);

  const streaming = chatTurns.some(t => t.streaming);
  // In Chat mode, alphanumeric keys go to the prompt composer (including 'q' and '/')
  memory['asking'] = held.mode === 0 || held.demoEditing || held.confirmDemo !== null;

  const targetIdx = Math.max(0, targets.findIndex(t => t.id === held.target));
  const activeTarget = targets[targetIdx] ?? targets[0]!;

  usePress((input, key) => {
    if (held.confirmDemo !== null) {
      if (key.escape || input === 'n') held.confirmDemo = null;
      else if (key.leftArrow || key.rightArrow || key.tab || input === 'h' || input === 'l') {
        held.confirmDemo = held.confirmDemo === 'cancel' ? 'confirm' : 'cancel';
      } else if (input === 'y') {
        held.confirmDemo = null;
        link.send({
          type: 'demo_start',
          fleet: activeTarget.id,
          phase_seconds: Number(held.demoSeconds) || 30,
          concurrency: Number(held.demoConcurrency) || 8,
        });
      } else if (key.return) {
        const picked = held.confirmDemo;
        held.confirmDemo = null;
        if (picked === 'confirm') {
          link.send({
            type: 'demo_start',
            fleet: activeTarget.id,
            phase_seconds: Number(held.demoSeconds) || 30,
            concurrency: Number(held.demoConcurrency) || 8,
          });
        }
      }
      redraw();
      return;
    }

    if (held.mode === 0) {
      if (key.escape) {
        if (streaming) cancelAsk();
        else back();
        redraw();
        return;
      }
      if (key.ctrl && input === 'o') {
        held.expandReasoning = !held.expandReasoning;
      } else if (key.ctrl && input === 'u') {
        held.draft = '';
      } else if (key.ctrl && input === 'l') {
        clearChat();
        held.scroll = 0;
      } else if (key.tab) {
        held.mode = 1;
      } else if (!held.draft && (input === '[' || input === ']')) {
        const dir = input === ']' ? 1 : -1;
        held.target = targets[(targetIdx + dir + targets.length) % targets.length]!.id;
      } else if (key.upArrow) {
        held.scroll += 2;
      } else if (key.downArrow) {
        held.scroll = Math.max(0, held.scroll - 2);
      } else if (key.pageUp) {
        held.scroll += 8;
      } else if (key.pageDown) {
        held.scroll = Math.max(0, held.scroll - 8);
      } else if (key.return) {
        const prompt = held.draft.trim();
        if (prompt && !streaming) {
          held.draft = '';
          held.scroll = 0;
          sendAsk(activeTarget.id, prompt, held.maxTokens);
        }
      } else if (key.backspace || key.delete) {
        held.draft = [...held.draft].slice(0, -1).join('');
      } else if (input && !key.ctrl && !key.meta) {
        held.draft += input.replace(/\p{Cc}/gu, '');
      }
      redraw();
      return;
    }

    if (held.demoEditing) {
      const slot = held.demoCursor === 1 ? 'demoSeconds' : 'demoConcurrency';
      const cur = held[slot];
      if (key.escape || key.return) held.demoEditing = false;
      else if (key.backspace || key.delete) held[slot] = [...cur].slice(0, -1).join('');
      else if (key.ctrl && input === 'u') held[slot] = '';
      else if (input && !key.ctrl && !key.meta) held[slot] = cur + input.replace(/\p{Cc}/gu, '');
      redraw();
      return;
    }

    if (key.escape) {
      if (demoStatus?.running) link.send({type: 'demo_stop'});
      else back();
      return;
    }
    if (input === '1' || key.tab) held.mode = 0;
    else if (input === '[' || input === ']') {
      const dir = input === ']' ? 1 : -1;
      held.target = targets[(targetIdx + dir + targets.length) % targets.length]!.id;
    } else if (key.upArrow || input === 'k') held.demoCursor = clamp(held.demoCursor - 1, 4);
    else if (key.downArrow || input === 'j') held.demoCursor = clamp(held.demoCursor + 1, 4);
    else if (input === 'v') toggleDensity();
    else if (key.return) {
      if (held.demoCursor === 0) {
        held.target = targets[(targetIdx + 1) % targets.length]!.id;
      } else if (held.demoCursor === 1 || held.demoCursor === 2) {
        held.demoEditing = true;
      } else if (demoStatus?.running) {
        link.send({type: 'demo_stop'});
      } else {
        held.confirmDemo = 'cancel';
      }
    }
    redraw();
  });

  const top: Row[] = [
    [
      s('Narwhal  ', 'brand'),
      s('Ask  ', 'strong'),
      s(`target ${activeTarget.label}`, 'info'),
      ...(streaming ? [s('   streaming reply (Esc to cancel)', 'warn')] : []),
      ...(demoStatus?.running ? [s(`   ${demoStatus.note}`, 'warn')] : []),
    ],
    modeTabs(held.mode),
  ];

  const room = bodyRoom(rows, top.length, compact);
  let body: Row[] = [];
  let footRows: Row[] = [];

  if (held.mode === 0) {
    const transcript: Row[] = [];
    if (chatTurns.length === 0) {
      transcript.push([
        s('Type a prompt below and press Enter to stream reply and reasoning tokens.', 'muted'),
      ]);
      transcript.push([
        s('Each turn reports its prefill and decode engines, TTFT, throughput, and KV cache share.', 'muted'),
      ]);
    } else {
      for (const turn of chatTurns) {
        transcript.push([s('you  ', 'info'), s(turn.prompt, 'strong')]);
        if (turn.reasoning) {
          const rSecs = turn.done?.reasoning_seconds;
          const rToks = turn.done?.reasoning_tokens;
          const header = turn.streaming && !turn.reply
            ? 'Thinking...'
            : `Thought${rSecs ? ` for ${rSecs.toFixed(1)}s` : ''}${rToks ? ` (${rToks} tok)` : ''} (Ctrl+O to ${held.expandReasoning ? 'collapse' : 'expand'})`;
          transcript.push([s(`  ${header}`, 'muted')]);
          if (held.expandReasoning || (turn.streaming && !turn.reply)) {
            for (const row of wrap(turn.reasoning, 'muted', Math.max(20, width - 4), 6)) {
              transcript.push([s('    '), ...row]);
            }
          }
        }
        if (turn.reply) {
          for (const row of wrap(turn.reply, '', Math.max(20, width - 2), 16)) {
            transcript.push([s('  '), ...row]);
          }
        } else if (turn.streaming && !turn.reasoning) {
          transcript.push([s('  Waiting for first token...', 'muted')]);
        }
        if (turn.cancelled) {
          transcript.push([s('  [cancelled]', 'warn')]);
        } else if (turn.error) {
          transcript.push(...wrap(`  Error: ${turn.error}`, 'bad', width, 2));
        } else if (turn.done) {
          const pre = turn.done.engines.prefill ?? '-';
          const dec = turn.done.engines.decode ?? '-';
          const ttft = seconds(turn.done.ttft_s);
          const tps = turn.done.tokens_per_second !== null ? `${turn.done.tokens_per_second.toFixed(1)} tok/s` : '-';
          const cache = turn.done.cache_share ? ` ${glyph.dot()} cache ${turn.done.cache_share}` : '';
          const routedFleet = turn.done.fleet ? ` ${glyph.dot()} fleet ${turn.done.fleet}` : '';
          transcript.push([
            s('  prefill ', 'muted'),
            s(pre, 'prefill'),
            s(` ${glyph.arrow()} decode `, 'muted'),
            s(dec, 'decode'),
            s(` ${glyph.dot()} TTFT ${ttft} ${glyph.dot()} ${tps}${cache}${routedFleet}`, 'muted'),
          ]);
        }
        transcript.push([]);
      }
    }

    const avail = Math.max(1, room - 2);
    const maxUp = Math.max(0, transcript.length - avail);
    held.scroll = Math.min(held.scroll, maxUp);
    const startIdx = Math.max(0, transcript.length - avail - held.scroll);
    const shownTranscript = transcript.slice(startIdx, startIdx + avail);
    const composer: Row = [
      s(`${glyph.cursor()}ask `, 'info'),
      s(held.draft || (streaming ? 'streaming...' : 'prompt (or [ / ] to switch fleet)'), held.draft ? 'strong' : 'muted'),
      s(!streaming ? glyph.caret() : ''),
    ];
    body = [
      ...shownTranscript,
      ...(transcript.length > avail ? [extent(startIdx, shownTranscript.length, transcript.length, 'lines')] : []),
      composer,
    ];
    footRows = [
      refused ? [s(refused, 'bad')] : status ? [s(status, 'info')] : [s(`max_tokens ${held.maxTokens}   target ${activeTarget.label}`, 'muted')],
      hints(
        streaming
          ? [['esc', 'cancel stream'], ['ctrl+o', 'reasoning']]
          : [['enter', 'send'], ['[ ]', 'target'], ['ctrl+o', 'reasoning'], ['ctrl+l', 'clear'], ['tab', 'demo'], ['esc', 'back']],
        width,
      ),
    ];
  } else {
    const demoControls: [label: string, val: string, note: string][] = [
      [
        'fleet',
        activeTarget.label,
        activeTarget.id === '@endpoint'
          ? 'multi-fleet HAProxy endpoint receiving two-phase demo load'
          : 'local run directory receiving two-phase demo load',
      ],
      ['phase seconds', held.demoSeconds, 'duration of phase 1 (long replies) and phase 2 (long prompts)'],
      ['concurrency', held.demoConcurrency, 'concurrent requests in flight during each phase'],
      [
        demoStatus?.running ? '[ Stop demo load ]' : '[ Start demo load ]',
        '',
        demoStatus?.running ? 'cancel active demo requests immediately' : 'puts two-phase traffic load on the selected fleet',
      ],
    ];
    const epNames = place.endpointFleets?.length
      ? place.endpointFleets.join(',')
      : state.fleets.map(f => f.name).join(',') || 'all';
    const targetFlag = activeTarget.id === '@endpoint' ? `--fleet ${epNames}` : `--run ${activeTarget.id}`;
    const cli = `narwhal dev demo ${targetFlag} --phase-seconds ${held.demoSeconds || '30'} --concurrency ${held.demoConcurrency || '8'}`;
    body = [
      ...demoControls.map(([label, val, note], idx): Row => {
        const on = idx === held.demoCursor;
        const ed = on && held.demoEditing;
        return [
          s(on ? glyph.cursor() : '  ', 'info'),
          s(label.padEnd(20), on ? 'chosen' : idx === 3 ? 'info' : 'strong'),
          ...(val ? [s(val, ''), s(ed ? glyph.caret() : ''), s(`   ${note}`, 'muted')] : [s(`  ${note}`, 'muted')]),
        ];
      }),
      [],
      [s('$ ', 'muted'), s(cli, 'info')],
      ...(demoStatus
        ? [
            [],
            [
              s('Demo status  ', 'strong'),
              s(demoStatus.running ? 'running' : 'idle', demoStatus.running ? 'warn' : 'ok'),
              s(`   ${demoStatus.note}`, ''),
            ],
            ...(demoStatus.error ? wrap(demoStatus.error, 'bad', width, 2) : []),
          ]
        : []),
    ];

    const mark = glyph.cursor().trim();
    const first: Row =
      held.confirmDemo !== null
        ? [
            s(`Send two-phase demo load (${held.demoConcurrency} concurrent) to ${activeTarget.label}?  `, 'warn'),
            held.confirmDemo === 'cancel' ? s(`[${mark} Cancel ]`, 'chosen') : s('  Cancel  ', 'muted'),
            s('  '),
            held.confirmDemo === 'confirm' ? s(`[${mark} Start demo load ]`, 'warn') : s('  Start demo load  ', 'muted'),
          ]
        : [s('Demo sends long-reply then long-prompt load so you can watch engines switch roles.', 'muted')];
    footRows = [
      first,
      hints(
        held.confirmDemo !== null
          ? [['tab/arrows', 'choose'], ['enter', 'select'], ['esc', 'cancel']]
          : [['1/tab', 'chat'], [glyph.up(), 'select'], ['enter', 'edit/run'], ['[ ]', 'fleet'], ['esc', 'back'], ['q', 'quit']],
        width,
      ),
    ];
  }

  return (
    <Frame
      path={['narwhal', 'ask', MODES[held.mode]!.toLowerCase()]}
      top={top}
      body={body}
      foot={footRows}
      compact={compact}
    />
  );
}
