import {useWindowSize} from 'ink';
import {useReducer} from 'react';
import {across, Frame, glyph, hints, type Row, s, wrap} from '../draw.js';
import {clamp, isCompact, type PageProps, usePress} from '../nav.js';

const THEME_CHOICES: [value: 'auto' | 'dark' | 'light', note: string][] = [
  ['auto', 'detect terminal background from COLORFGBG or NO_COLOR'],
  ['dark', 'high-contrast bright cyan and magenta palette for dark terminals'],
  ['light', 'deep slate, teal, and plum palette for light terminals'],
];

const DENSITY_CHOICES: [value: 'auto' | 'comfortable' | 'compact', note: string][] = [
  ['auto', 'compact on 80x24 and narrow terminals, comfortable on larger screens'],
  ['comfortable', 'show full rules, generous spacing, and expanded figure headers'],
  ['compact', 'condense tables and headers so more engines and charts fit on screen'],
];

const WINDOW_CHOICES: [value: number, note: string][] = [
  [10, '10-second rolling window for rapid burst and switch inspection'],
  [30, '30-second default rolling window balancing responsiveness and stability'],
  [300, '5-minute rolling window for steady-state SLO and throughput trends'],
];

export function Settings({state, settings, saveSettings, status, refused, density, back, memory}: PageProps<'settings'>) {
  const {columns, rows} = useWindowSize();
  const width = across(columns);
  const compact = isCompact(density, columns, rows);
  const [, redraw] = useReducer((c: number) => c + 1, 0);

  const held = (memory['settings:ui'] ??= {cursor: 0, editingFleet: false, draftFleet: ''}) as {
    cursor: number;
    editingFleet: boolean;
    draftFleet: string;
  };
  memory['asking'] = held.editingFleet;

  const fleetNames = ['', ...new Set(state.fleets.map(f => f.name))];
  const saved = settings.saved;
  const eff = settings.effective;
  const over = settings.overrides;

  const cycleField = (idx: number, dir: number) => {
    if (idx === 0) {
      const pos = THEME_CHOICES.findIndex(([v]) => v === saved.theme);
      const next = THEME_CHOICES[(Math.max(0, pos) + dir + THEME_CHOICES.length) % THEME_CHOICES.length]![0];
      saveSettings({theme: next});
    } else if (idx === 1) {
      const pos = DENSITY_CHOICES.findIndex(([v]) => v === saved.density);
      const next = DENSITY_CHOICES[(Math.max(0, pos) + dir + DENSITY_CHOICES.length) % DENSITY_CHOICES.length]![0];
      saveSettings({density: next});
    } else if (idx === 2) {
      const pos = WINDOW_CHOICES.findIndex(([v]) => v === saved.window_s);
      const next = WINDOW_CHOICES[(Math.max(0, pos) + dir + WINDOW_CHOICES.length) % WINDOW_CHOICES.length]![0];
      saveSettings({window_s: next});
    } else if (idx === 3) {
      const list = fleetNames.includes(saved.default_fleet) ? fleetNames : [...fleetNames, saved.default_fleet];
      const pos = list.indexOf(saved.default_fleet);
      const next = list[(Math.max(0, pos) + dir + list.length) % list.length]!;
      saveSettings({default_fleet: next});
    }
  };

  usePress((input, key) => {
    if (held.editingFleet) {
      if (key.escape) {
        held.editingFleet = false;
      } else if (key.return) {
        held.editingFleet = false;
        saveSettings({default_fleet: held.draftFleet.trim()});
      } else if (key.backspace || key.delete) {
        held.draftFleet = [...held.draftFleet].slice(0, -1).join('');
      } else if (key.ctrl && input === 'u') {
        held.draftFleet = '';
      } else if (input && !key.ctrl && !key.meta) {
        held.draftFleet += input.replace(/\p{Cc}/gu, '');
      }
      redraw();
      return;
    }

    if (key.escape) {
      back();
      return;
    }
    if (key.upArrow || input === 'k') held.cursor = clamp(held.cursor - 1, 4);
    else if (key.downArrow || input === 'j' || key.tab) held.cursor = key.tab ? (held.cursor + 1) % 4 : clamp(held.cursor + 1, 4);
    else if (key.leftArrow || input === '[') cycleField(held.cursor, -1);
    else if (key.rightArrow || input === ']' || input === ' ') cycleField(held.cursor, 1);
    else if (input === 'e' && held.cursor === 3) {
      held.draftFleet = saved.default_fleet;
      held.editingFleet = true;
    } else if (key.return) {
      if (held.cursor === 3 && fleetNames.length <= 1) {
        held.draftFleet = saved.default_fleet;
        held.editingFleet = true;
      } else {
        cycleField(held.cursor, 1);
      }
    }
    redraw();
  });

  const themeNote = THEME_CHOICES.find(([v]) => v === saved.theme)?.[1] ?? '';
  const densityNote = DENSITY_CHOICES.find(([v]) => v === saved.density)?.[1] ?? '';
  const windowNote = WINDOW_CHOICES.find(([v]) => v === saved.window_s)?.[1] ?? '';
  const fleetNote = 'fleet highlighted first when opening Home (press e to type any saved name)';

  const entries: {label: string; savedVal: string; effVal: string; override?: string; note: string; editing?: boolean}[] = [
    {label: 'theme', savedVal: saved.theme, effVal: eff.theme, override: over['theme'], note: themeNote},
    {label: 'density', savedVal: saved.density, effVal: eff.density, override: over['density'], note: densityNote},
    {label: 'time window', savedVal: `${saved.window_s}s`, effVal: `${eff.window_s}s`, override: over['window_s'], note: windowNote},
    {
      label: 'default fleet',
      savedVal: held.editingFleet ? held.draftFleet : saved.default_fleet || '(none)',
      effVal: eff.default_fleet || '(none)',
      override: over['default_fleet'],
      note: fleetNote,
      editing: held.editingFleet,
    },
  ];

  const rowsOut: Row[] = [
    [s('Settings file  ', 'muted'), s(settings.path, 'info'), s('  (mode 0600; CLI flags and env vars override saved values)', 'muted')],
    [],
    ...entries.map((entry, idx): Row => {
      const on = idx === held.cursor;
      return [
        s(on ? glyph.cursor() : '  ', 'info'),
        s(entry.label.padEnd(16), on ? 'chosen' : 'strong'),
        s(entry.savedVal, entry.editing ? 'strong' : 'info'),
        s(entry.editing ? glyph.caret() : ''),
        ...(entry.override
          ? [s(`   active: ${entry.effVal} via ${entry.override}`, 'warn')]
          : [s(`   ${entry.note}`, 'muted')]),
      ];
    }),
  ];

  if (refused) rowsOut.push([], ...wrap(refused, 'bad', width, 2));

  const current = entries[held.cursor]!;
  return (
    <Frame
      path={['narwhal', 'settings']}
      top={[[s('Narwhal  ', 'brand'), s('Settings', 'strong'), s('   persisted across sessions', 'muted')]]}
      body={rowsOut}
      foot={[
        [s(`${current.label}: ${current.note}`, 'muted')],
        status
          ? [s(status, 'info')]
          : hints(
              held.editingFleet
                ? [['enter', 'save'], ['ctrl+u', 'clear'], ['esc', 'cancel']]
                : [[glyph.up(), 'select'], ['enter/[ ]', 'change'], ['e', 'type fleet'], ['esc', 'back'], ['q', 'quit']],
              width,
            ),
      ]}
      compact={compact}
    />
  );
}
