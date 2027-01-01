import {useInput, useWindowSize} from 'ink';
import {useState} from 'react';
import {Frame, glyph, Lines, menu, type Row, s} from '../draw.js';
import {clamp, type PageProps, type Place} from '../nav.js';
import type {Area, State} from '../protocol.js';

export type Hit = {label: string; note: string; place: Place};

export function search(text: string, state: State, areas: Area[]): Hit[] {
  const all: Hit[] = [
    ...state.fleets.map((fleet): Hit => ({label: fleet.name, note: 'fleet', place: {page: 'fleet', fleet: fleet.name}})),
    ...areas.map((area): Hit => ({label: area.title, note: area.note, place: {page: 'area', area: area.id}})),
    ...areas.flatMap(area => area.commands.map((command): Hit => ({label: command.name, note: command.summary, place: {page: 'area', area: area.id, command: command.name}}))),
    ...state.fleets.flatMap(fleet => fleet.engines.map((engine): Hit => ({label: `${fleet.name}/${engine.id}`, note: `${engine.role} engine, ${engine.state}`, place: {page: 'fleet', fleet: fleet.name, engine: engine.id}}))),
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
  const visible = Math.max(3, rows - 7);
  const hits = search(text, state, areas);
  const choose = (from: Hit[], index: number) => {
    const hit = from[clamp(index, from.length)];
    if (hit) go(hit.place, true);
  };
  useInput((input, key) => {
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
  const from = Math.max(0, Math.min(index - visible + 1, hits.length - visible));
  const shown: Row[] = hits.length > 0 ? menu(hits.slice(from, from + visible).map(hit => [hit.label, hit.note]), index - from) : [[s('Nothing matches', 'muted')]];
  return (
    <Frame path={['narwhal', 'find']} keys={[[glyph.up(), 'choose'], ['enter', 'open'], ['esc', 'close']]}>
      <Lines rows={[[s(`${glyph.cursor()}/`, 'warn'), s(text || 'fleet, engine, or action', text ? '' : 'muted'), s(text ? glyph.caret() : '')], [], ...shown]} />
    </Frame>
  );
}
