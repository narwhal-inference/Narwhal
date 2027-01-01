import {useWindowSize} from 'ink';
import {across, Frame, glyph, hints, type Row, s, wrap} from '../draw.js';
import {useState} from 'react';
import {type PageProps, usePress} from '../nav.js';

const FIELDS = ['where', 'name'] as const;
type Field = (typeof FIELDS)[number];
const HELP: Record<Field, string> = {
  where: 'a run directory, a fleet file, or HOST:DIRECTORY for a fleet on another machine',
  name: 'lowercase letters, digits, and hyphens',
};
const LABEL = 8;

const suggest = (where: string) =>
  (where.split(':')[0] !== where && !where.startsWith('/') ? where.split(':')[0]!.split('@').at(-1)! : where.split('/').filter(part => part && !/^(runs|dev|narwhal-fleet\.ya?ml)$/.test(part)).at(-1) ?? '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');

export function Add({back, save, refused}: PageProps<'add'>) {
  const {columns} = useWindowSize();
  const [field, setField] = useState<Field>('where');
  const [typed, setTyped] = useState<Record<Field, string>>({where: '', name: ''});
  const values = {where: typed.where, name: typed.name || suggest(typed.where)};
  usePress((input, key) => {
    const other = field === 'where' ? 'name' : 'where';
    if (key.escape) back();
    else if (key.tab || key.upArrow || key.downArrow) setField(other);
    else if (key.return) {
      if (field === 'where' && values.where) setField('name');
      else if (values.where && values.name) save(values.name, values.where);
    } else if (key.backspace || key.delete) setTyped({...typed, [field]: [...values[field]].slice(0, -1).join('')});
    else if (input && !key.ctrl && !key.meta) setTyped({...typed, [field]: (field === 'name' ? typed.name : values.where) + input.replace(/\p{Cc}/gu, '')});
  });
  const line = (one: Field): Row => [s(one === field ? glyph.cursor() : '  ', 'info'), s(one.padEnd(LABEL), 'strong'), s(values[one], one === 'name' && !typed.name ? 'muted' : ''), s(one === field ? glyph.caret() : ''), s(values[one] ? '' : ` ${HELP[one]}`, 'muted')];
  return (
    <Frame
      path={['narwhal', 'add a fleet']}
      top={[[s('Add a fleet', 'brand'), s('   it joins the list under this name', 'muted')]]}
      body={[...FIELDS.map(line), [], ...(refused ? wrap(refused, 'bad', across(columns)) : [])]}
      foot={[[s(HELP[field], 'muted')], hints([['enter', field === 'where' ? 'next' : 'save'], ['tab', 'other field'], ['esc', 'cancel']])]}
    />
  );
}
