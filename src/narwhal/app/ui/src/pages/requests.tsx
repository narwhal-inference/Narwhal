import {useWindowSize} from 'ink';
import {useEffect, useReducer} from 'react';
import {across, bodyRoom, type Cell, clip, extent, Frame, glyph, hints, rate, type Row, s, seconds, slice, table, wrap} from '../draw.js';
import {clamp, isCompact, type PageProps, step, usePress} from '../nav.js';
import type {JournalRequestItem} from '../protocol.js';

const FILTERS = ['recent', 'slow', 'failed', 'retried', 'summary'] as const;
type FilterMode = (typeof FILTERS)[number];

const FILTER_LABELS: Record<FilterMode, string> = {
  recent: 'Recent',
  slow: 'Slow',
  failed: 'Failed',
  retried: 'Retried',
  summary: 'Summary',
};

type RequestsMemory = {
  fleet: string;
  filter: FilterMode;
  at: number;
  selectedRid: string | null;
};

function filterTabs(active: FilterMode): Row {
  return FILTERS.flatMap((flt, idx): Row => {
    const gap = s(idx === 0 ? '' : '  ');
    const label = FILTER_LABELS[flt];
    return flt === active
      ? [gap, s(` ${idx + 1} ${label} `, 'prefill_pill')]
      : [gap, s(`${idx + 1}`, 'keycap'), s(` ${label}`, 'muted')];
  });
}

function renderRequestDetail(item: JournalRequestItem): Row[] {
  const rows: Row[] = [
    [
      s('Request  ', 'muted'),
      s(item.rid, 'strong'),
      s('   outcome  ', 'muted'),
      s(item.terminal, item.terminal === 'completed' ? 'ok' : 'bad'),
      s(`   attempts ${item.attempts}`, item.retried ? 'warn' : 'muted'),
    ],
    [],
    [s('engines & placement', 'strong')],
    [
      s('  prefill engine        ', 'muted'),
      s(item.prefill_iid, 'prefill'),
      s(` (${item.prefill_role}${item.lending ? ', decode lending' : ''})`, 'muted'),
    ],
    [
      s('  decode engine         ', 'muted'),
      s(item.decode_iid, 'decode'),
      s(item.single_leg ? ' (single-leg)' : ' (disaggregated KV handoff)', 'muted'),
    ],
    [
      s('  tokens                ', 'muted'),
      s(`${item.input_len} input, ${item.output_len ?? '-'} output, ${item.cached_tokens} cached`, ''),
    ],
    [],
    [s('timings', 'strong')],
  ];
  for (const [k, v] of Object.entries(item.timings)) {
    rows.push([s(`  ${k.padEnd(22)}`, 'muted'), s(seconds(v), 'info')]);
  }
  if (Object.keys(item.timings).length === 0) {
    rows.push([s('  no timing breakdown recorded on this row', 'muted')]);
  }
  if (item.attempt_failures.length > 0 || item.error) {
    rows.push([], [s('retries & failures', 'strong')]);
    for (const fail of item.attempt_failures) {
      rows.push([
        s(`  ${fail.phase.padEnd(14)}`, 'warn'),
        s(`${fail.iid.padEnd(12)}`, 'strong'),
        s(fail.reason, 'bad'),
      ]);
    }
    if (item.error) rows.push([s(`  error: ${item.error}`, 'bad')]);
  }
  return rows;
}

export function Requests(props: PageProps<'requests'>) {
  const {place, state, status, density, toggleDensity, back, journalResult, link, memory} = props;
  const {columns, rows} = useWindowSize();
  const width = across(columns);
  const compact = isCompact(density, columns, rows);
  const [, redraw] = useReducer((c: number) => c + 1, 0);

  const initialFleet = place.fleet ?? state.fleets[0]?.location ?? '';
  const held = (memory['requests:state'] ??= {
    fleet: initialFleet,
    filter: place.filter ?? 'recent',
    at: 0,
    selectedRid: null,
  } satisfies RequestsMemory) as RequestsMemory;

  useEffect(() => {
    if (place.fleet) held.fleet = place.fleet;
    if (place.filter) held.filter = place.filter;
    held.selectedRid = null;
    link.send({type: 'journal_query', fleet: held.fleet, filter: held.filter === 'summary' ? 'recent' : held.filter});
    redraw();
  }, [place.fleet, place.filter, link]);

  const query = (fleetLoc: string, flt: FilterMode) => {
    link.send({type: 'journal_query', fleet: fleetLoc, filter: flt === 'summary' ? 'recent' : flt});
  };

  const fleets = state.fleets;
  const fleetObj = fleets.find(f => f.location === held.fleet) ?? fleets[0];
  const items = journalResult?.requests ?? [];
  held.at = clamp(held.at, items.length);
  const openedItem = held.selectedRid ? items.find(r => r.rid === held.selectedRid) ?? items[held.at] : null;

  const top: Row[] = [
    [
      s('Narwhal  ', 'brand'),
      s('Requests  ', 'strong'),
      ...(fleetObj ? [s(`fleet ${fleetObj.name} (${fleetObj.target})`, 'info')] : []),
      ...(journalResult?.files && journalResult.files.length > 0
        ? [s(`   ${journalResult.files.length} journal file(s)`, 'muted')]
        : []),
    ],
    filterTabs(held.filter),
  ];

  const room = bodyRoom(rows, top.length, compact);

  usePress((input, key) => {
    if (openedItem) {
      if (key.escape || key.leftArrow) {
        held.selectedRid = null;
        redraw();
      }
      return;
    }

    const by = step(input, key, Math.max(1, room - 3));
    if (by !== 0 && held.filter !== 'summary') {
      held.at = clamp(held.at + by, items.length);
    } else if (/^[1-5]$/.test(input)) {
      held.filter = FILTERS[Number(input) - 1]!;
      held.at = 0;
      query(held.fleet, held.filter);
    } else if (input === '[' || input === ']' || key.tab) {
      const idx = FILTERS.indexOf(held.filter);
      const dir = input === '[' || (key.tab && key.shift) ? -1 : 1;
      held.filter = FILTERS[(idx + dir + FILTERS.length) % FILTERS.length]!;
      held.at = 0;
      query(held.fleet, held.filter);
    } else if (input === 'f' && fleets.length > 1) {
      const fIdx = fleets.findIndex(f => f.location === held.fleet);
      held.fleet = fleets[(fIdx + 1) % fleets.length]!.location;
      held.at = 0;
      query(held.fleet, held.filter);
    } else if (input === 'r') {
      query(held.fleet, held.filter);
    } else if (input === 'v') {
      toggleDensity();
    } else if (key.return && held.filter !== 'summary' && items[held.at]) {
      held.selectedRid = items[held.at]!.rid;
    } else if (key.escape) {
      back();
      return;
    }
    redraw();
  });

  let body: Row[] = [];
  if (!journalResult) {
    body = [[s('Loading request journal...', 'muted')]];
  } else if (openedItem) {
    body = renderRequestDetail(openedItem);
  } else if (journalResult.mode === 'remote') {
    const rf = journalResult.router_figures;
    body = [
      ...wrap(journalResult.notice, 'warn', width, 3),
      [],
      ...(rf
        ? [
            [s('Live router figures', 'strong'), s(`   ${rf.address || rf.target}`, 'muted')],
            [
              s('  served ', 'muted'),
              s(String(rf.served ?? 0), 'ok'),
              s('   failed ', 'muted'),
              s(String(rf.failed ?? 0), rf.failed ? 'bad' : 'strong'),
              s('   unserved ', 'muted'),
              s(String(rf.unserved ?? 0), rf.unserved ? 'warn' : 'strong'),
              ...(rf.attainment !== null && rf.attainment !== undefined
                ? [s('   SLO ', 'muted'), s(`${(rf.attainment * 100).toFixed(1)}%`, 'info')]
                : []),
            ],
            [
              s('  TTFT p50 / p95   ', 'muted'),
              s(`${seconds(rf.ttft_p50)} / ${seconds(rf.ttft_p95)}`, 'strong'),
              s('   TPOT p50 / p95   ', 'muted'),
              s(`${seconds(rf.tpot_p50)} / ${seconds(rf.tpot_p95)}`, 'strong'),
            ],
            [
              s('  throughput       ', 'muted'),
              s(`${rate(rf.requests_per_second)} req/s   ${rate(rf.output_tokens_per_second)} tok/s`, 'info'),
            ],
          ]
        : [[s('Waiting for router telemetry...', 'muted')]]),
    ];
  } else if (journalResult.mode === 'empty') {
    body = [[s(journalResult.notice || 'No request journal entries yet.', 'muted')]];
  } else if (held.filter === 'summary' && journalResult.summary) {
    const sum = journalResult.summary;
    const slo = (sum['slo'] ?? {}) as Record<string, unknown>;
    const ttft = (sum['ttft_s'] ?? {}) as Record<string, number | null>;
    const tpot = (sum['tpot_s'] ?? {}) as Record<string, number | null>;
    const cache = (sum['prefix_cache'] ?? {}) as Record<string, unknown>;
    const retries = (sum['retries'] ?? {}) as Record<string, unknown>;
    body = [
      [
        s('Journal files  ', 'muted'),
        s(journalResult.files.map(f => f.split('/').slice(-2).join('/')).join(', '), 'info'),
      ],
      [
        s('Requests       ', 'muted'),
        s(String(sum['requests'] ?? 0), 'strong'),
        s('   SLO attainment  ', 'muted'),
        s(
          typeof slo['overall_attainment'] === 'number'
            ? `${(slo['overall_attainment'] * 100).toFixed(1)}%`
            : '-',
          'ok',
        ),
      ],
      [
        s('TTFT p50/p95   ', 'muted'),
        s(`${seconds(ttft['p50'] ?? null)} / ${seconds(ttft['p95'] ?? null)}`, ''),
        s('   TPOT p50/p95  ', 'muted'),
        s(`${seconds(tpot['p50'] ?? null)} / ${seconds(tpot['p95'] ?? null)}`, ''),
      ],
      [
        s('Prefix cache   ', 'muted'),
        s(`${cache['hit_requests'] ?? 0} hits (${cache['cached_tokens'] ?? 0} tokens)`, 'info'),
        s(`   retries ${retries['requests'] ?? 0}`, 'muted'),
      ],
      ...(sum['what_if_command'] ? [[], [s('Replay: ', 'muted'), s(String(sum['what_if_command']), 'info')]] : []),
    ];
  } else if (items.length === 0) {
    body = [[s(`No ${held.filter} requests matched in ${journalResult.files.length} journal file(s).`, 'muted')]];
  } else {
    const tableRoom = Math.max(1, room - (compact ? 1 : 2));
    const list = slice(items.length, held.at, tableRoom);
    const visible = items.slice(list.from, list.from + list.size);
    const rowsCells: Cell[][] = visible.map((item, idx) => {
      const on = list.from + idx === held.at;
      return [
        [s(on ? glyph.cursor() : '  ', 'info'), s(clip(item.rid, 18), on ? 'chosen' : 'strong')],
        [s(clip(item.terminal, 12), item.terminal === 'completed' ? 'ok' : 'bad')],
        [s(clip(item.prefill_iid, 9), 'prefill')],
        [s(clip(item.decode_iid, 9), 'decode')],
        [s(`${item.input_len}/${item.output_len ?? '-'}`)],
        [s(item.cached_tokens > 0 ? String(item.cached_tokens) : '-', item.cached_tokens > 0 ? 'info' : 'muted')],
        [s(seconds(item.ttft_s))],
        [s(seconds(item.tpot_s))],
        [s(item.attempts > 1 ? `${item.attempts}x` : '1x', item.retried ? 'warn' : 'muted')],
      ];
    });
    body = [
      ...table(
        [
          {name: 'request'},
          {name: 'outcome'},
          {name: 'prefill'},
          {name: 'decode'},
          {name: 'in/out', right: true},
          {name: 'cache', right: true},
          {name: 'TTFT', right: true},
          {name: 'TPOT', right: true},
          {flex: true, name: 'tries'},
        ],
        rowsCells,
        width,
        compact,
      ),
      ...(list.more ? [extent(list.from, list.size, items.length, 'requests')] : []),
    ];
  }

  const keys: [string, string][] = openedItem
    ? [['esc', 'back to list'], ['q', 'quit']]
    : [
        ['1-5/[ ]', 'filter'],
        [glyph.up(), 'select'],
        ['enter', 'timings'],
        ...(fleets.length > 1 ? [['f', 'fleet'] as [string, string]] : []),
        ['r', 'refresh'],
        ['esc', 'back'],
        ['q', 'quit'],
      ];

  const firstFoot: Row = openedItem
    ? [s(`Inspecting ${openedItem.rid}: press Esc to return to the request list`, 'muted')]
    : journalResult?.files && journalResult.files.length > 0
      ? [s(`Read ${journalResult.files.map(f => f.split('/').at(-1)).join(' + ')}`, 'muted')]
      : [s('Request journal browser', 'muted')];

  return (
    <Frame
      path={['narwhal', 'requests', openedItem ? openedItem.rid : held.filter]}
      top={top}
      body={body}
      foot={[status ? [s(status, 'info')] : firstFoot, hints(keys, width)]}
      compact={compact}
    />
  );
}
