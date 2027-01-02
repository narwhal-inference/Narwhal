import {useWindowSize} from 'ink';
import {useState} from 'react';
import {across, bodyRoom, extent, Frame, glyph, hints, type Row, s, slice} from '../draw.js';
import {clamp, isCompact, type PageProps, step, usePress} from '../nav.js';

const KEY_ROWS: [key: string, scope: string, action: string][] = [
  ['/', 'everywhere', 'open Find to jump to any fleet, engine, screen, or command'],
  ['?', 'everywhere', 'open or close this keyboard reference'],
  [',', 'home / start', 'open persistent Settings (theme, density, time window, default fleet)'],
  ['q', 'everywhere', 'quit the app and restore the terminal'],
  ['esc', 'sub-screens', 'return to the previous screen, close a view, or cancel an active stream'],
  ['up/down, j/k', 'tables & menus', 'move selection or scroll lines one row at a time'],
  ['pgup/pgdn', 'tables & views', 'scroll one page up or down'],
  ['home/end', 'tables & views', 'jump to the first or last row'],
  ['enter', 'home / menus', 'open the selected fleet, form, request detail, or edit field'],
  ['1-8', 'home & fleet', 'open Watch, Explain, Logs, Journal, Ask, Charts, Events, or Tools'],
  ['tab / shift+tab', 'home, fleet, forms', 'cycle live views or move to the next form control'],
  ['[ / ]', 'views & forms', 'step to the previous or next fleet, engine, or subcommand tab'],
  ['v', 'views & forms', 'toggle between compact and comfortable density'],
  ['n', 'home & fleet', 'jump to the next fleet needing attention or next non-live engine'],
  ['s', 'fleet watch', 'cycle engine table sort order (engine, state, requests, role)'],
  ['i / enter', 'fleet watch', 'open live placement and load details for the selected engine or router'],
  ['l', 'fleet watch', 'open redacted logs filtered to the selected engine or router'],
  ['a', 'home', 'open Add a fleet to save a local, HOST:DIR, SSH, or Kubernetes fleet'],
  ['t', 'home / start', 'open Tools (files, monitoring, tunnels, host shells, bundles, completion)'],
  ['J', 'home & fleet', 'open the full Request journal browser with filters and request details'],
  ['f', 'requests', 'cycle across configured fleets in the Request journal browser'],
  ['space', 'forms', 'cycle choices or toggle boolean options on the selected form control'],
  ['ctrl+o', 'ask chat', 'expand or collapse reasoning tokens on completed chat turns'],
  ['ctrl+l', 'ask chat', 'clear the chat transcript on the Ask screen'],
  ['ctrl+u', 'ask & fields', 'clear the active prompt composer or text input field'],
  ['d', 'fleet watch', 'drain the selected live engine out of placement (with confirmation)'],
  ['e', 'fleet watch', 'readmit a drained or ejected engine back into placement'],
  ['c', 'fleet watch', 'cordon the selected engine into host-RAM warm standby'],
  ['o', 'fleet watch', 'restore the selected cordoned engine to active placement'],
  ['r', 'fleet watch', 'drain and restart the selected engine or router'],
  ['x', 'fleet watch', 'drain and remove the selected engine from router membership'],
  ['g / +', 'fleet watch', 'join a removed engine or engine entry file into membership'],
  ['W', 'fleet watch', 'start a whole-fleet wave drain (narwhal fleet drain --wave)'],
  ['R', 'fleet watch', 'readmit and rejoin configured engines (narwhal fleet reset)'],
  ['O', 'fleet watch', 'restore all cordoned warm-standby engines (narwhal fleet restore --all)'],
  ['A', 'fleet watch', 'run one autoscaling demand check (narwhal fleet autoscale --once)'],
];

export function Help({density, toggleDensity, back}: PageProps<'help'>) {
  const {columns, rows} = useWindowSize();
  const width = across(columns);
  const compact = isCompact(density, columns, rows);
  const [at, setAt] = useState(0);

  const top: Row[] = [
    [s('Narwhal  ', 'brand'), s('Keyboard reference', 'strong'), s('   every key across screens and live views', 'muted')],
  ];
  const room = Math.max(2, bodyRoom(rows, top.length, compact) - 1);
  const list = slice(KEY_ROWS.length, at, room);

  usePress((input, key) => {
    const by = step(input, key, list.size);
    if (by !== 0) setAt(clamp(at + by, KEY_ROWS.length));
    else if (input === 'v') toggleDensity();
    else if (key.escape || input === '?') back();
  });

  const header: Row = [
    s('  key'.padEnd(18), 'strong'),
    s('where'.padEnd(18), 'strong'),
    s('what it does', 'strong'),
  ];
  const bodyRows: Row[] = KEY_ROWS.slice(list.from, list.from + list.size).map(([k, scope, desc], idx) => {
    const on = list.from + idx === at;
    return [
      s(on ? glyph.cursor() : '  ', 'info'),
      s(k.padEnd(16), on ? 'chosen' : 'keycap'),
      s(scope.padEnd(18), 'muted'),
      s(desc, ''),
    ];
  });

  return (
    <Frame
      path={['narwhal', 'keys']}
      top={top}
      body={[header, ...bodyRows, ...(list.more ? [extent(list.from, list.size, KEY_ROWS.length, 'keys')] : [])]}
      foot={[
        [s(KEY_ROWS[at]?.[2] ?? '', 'muted')],
        hints([[glyph.up(), 'scroll'], ['v', compact ? 'comfortable' : 'compact'], ['?/esc', 'close'], ['q', 'quit']], width),
      ]}
      compact={compact}
    />
  );
}
