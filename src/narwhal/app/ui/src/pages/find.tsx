import {useWindowSize} from 'ink';
import {useState} from 'react';
import {extent, Frame, glyph, hints, inside, menu, type Row, s, slice} from '../draw.js';
import {clamp, type PageProps, type Place, resolveCommandPlace, usePress} from '../nav.js';
import type {Area, State} from '../protocol.js';

export type Hit = {label: string; note: string; place: Place};

export function search(text: string, state: State, areas: Area[]): Hit[] {
  const all: Hit[] = [
    ...state.fleets.map((fleet): Hit => ({
      label: fleet.name,
      note: `fleet, ${fleet.location}`,
      place: {page: 'fleet', fleet: fleet.location, name: fleet.name},
    })),
    ...areas.map((area): Hit => ({
      label: area.title,
      note: area.note,
      place: area.place ? resolveCommandPlace(area.place, state) : area.id === 'tools' ? {page: 'tools'} : {page: 'area', area: area.id},
    })),
    ...areas.flatMap(area =>
      area.commands.map((command): Hit => ({
        label: command.name,
        note: command.summary,
        place: command.place ? resolveCommandPlace(command.place, state, command.name) : {page: 'area', area: area.id, command: command.name},
      })),
    ),
    ...state.fleets.flatMap(fleet =>
      fleet.engines.map((engine): Hit => ({
        label: `${fleet.name}/${engine.id}`,
        note: `${engine.role} engine, ${engine.state}`,
        place: {page: 'fleet', fleet: fleet.location, name: fleet.name, engine: engine.id},
      })),
    ),
    {label: 'Add a fleet', note: 'on this computer, over SSH, or on Kubernetes', place: {page: 'add'}},
    {label: 'Settings', note: 'theme, density, time window, and default fleet', place: {page: 'settings'}},
    {label: 'Keyboard reference', note: 'every key across screens and live views', place: {page: 'help'}},
  ];
  const words = text.toLowerCase().split(/\s+/).filter(Boolean);
  const score = (hit: Hit): number => {
    const label = hit.label.toLowerCase();
    const whole = `${label} ${hit.note.toLowerCase()}`;
    if (!words.every(word => whole.includes(word))) return -1;
    return words.reduce((sum, word) => sum + (label === word ? 4 : label.startsWith(word) ? 3 : label.includes(word) ? 2 : 1), 0);
  };
  return all
    .map(hit => ({hit, points: score(hit)}))
    .filter(one => one.points >= 0)
    .sort((a, b) => b.points - a.points)
    .map(one => one.hit);
}

export function Find({state, areas, go, back}: PageProps<'find'>) {
  const {rows} = useWindowSize();
  const [text, setText] = useState('');
  const [at, setAt] = useState(0);
  const hits = search(text, state, areas);
  const choose = (from: Hit[], index: number) => {
    const hit = from[clamp(index, from.length)];
    if (hit) go(hit.place, true);
  };
  usePress((input, key) => {
    if (key.escape) back();
    else if (key.upArrow || key.downArrow) setAt(clamp(at + (key.downArrow ? 1 : -1), hits.length));
    else if (key.return) choose(hits, at);
    else if (key.backspace || key.delete) {
      setText([...text].slice(0, -1).join(''));
      setAt(0);
    } else if (input && !key.ctrl && !key.meta && !key.tab) {
      const typed = text + input.replace(/\p{Cc}/gu, '');
      setText(typed);
      setAt(0);
      if (/[\r\n]$/.test(input)) choose(search(typed, state, areas), 0);
    }
  });
  const index = clamp(at, hits.length);
  const {from, size, more} = slice(hits.length, index, inside(rows) - 5);
  const shown: Row[] =
    hits.length > 0
      ? menu(hits.slice(from, from + size).map(hit => [hit.label, hit.note]), index - from)
      : [[s('Nothing matches', 'muted')]];
  return (
    <Frame
      path={['narwhal', 'find']}
      top={[[s(`${glyph.cursor()}/`, 'warn'), s(text || 'fleet, engine, or action', text ? '' : 'muted'), s(text ? glyph.caret() : '')]]}
      body={[...shown, ...(more ? [extent(from, size, hits.length, 'matches')] : [])]}
      foot={[
        [s(hits[index] ? `${hits.length} ${hits.length === 1 ? 'match' : 'matches'}` : '', 'muted')],
        hints([[glyph.up(), 'choose'], ['enter', 'open'], ['esc', 'close']]),
      ]}
    />
  );
}
