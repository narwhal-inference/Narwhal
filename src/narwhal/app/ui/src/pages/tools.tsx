import {useWindowSize} from 'ink';
import {useEffect, useReducer} from 'react';
import {across, bodyRoom, extent, Frame, glyph, hints, type Row, s, wrap} from '../draw.js';
import {clamp, isCompact, type PageProps, usePress} from '../nav.js';
import {type ToolResult} from '../protocol.js';

const SECTIONS = ['Files', 'Monitor', 'Tunnels', 'Shell', 'Bundle', 'Completion'] as const;
const K8S_NAMESPACE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
type Section = 0 | 1 | 2 | 3 | 4 | 5;

const SECTION_INDEX: Record<string, Section> = {
  files: 0,
  monitor: 1,
  tunnels: 2,
  shell: 3,
  bundle: 4,
  completion: 5,
};

const COMPLETION_CHOICES: [value: string, note: string][] = [
  ['bash', 'print Bash completion script'],
  ['zsh', 'print Zsh completion script'],
  ['fish', 'print Fish completion script'],
  ['powershell', 'print PowerShell completion script'],
  ['install', 'detect your login shell and write completion under your profile'],
];

type ToolsMemory = {
  section: Section;
  cursor: number;
  editing: boolean;
  scroll: number;
  confirmBundle: 'cancel' | 'confirm' | null;
  requestedPreviewSig: string;
  previewedSig: string;
  lastToolResult: ToolResult | null;
  filePath: string;
  comparePath: string;
  monitorFleet: string;
  monitorRouter: string;
  targetsOut: string;
  tunnelHost: string;
  tunnelFleet: string;
  tunnelSpec: string;
  shellHost: string;
  shellFleet: string;
  shellRole: string;
  shellCommand: string;
  bundleRouter: string;
  bundleOut: string;
  bundleRun: string;
  bundleIncludeRequests: boolean;
  completionShell: string;
};

type Item =
  | {kind: 'field'; key: keyof ToolsMemory; label: string; help: string}
  | {kind: 'toggle'; key: 'bundleIncludeRequests'; label: string; help: string}
  | {kind: 'choice'; key: 'completionShell'; label: string; choices: [string, string][]}
  | {kind: 'action'; id: string; label: string; note: string};

function sectionTabs(active: Section): Row {
  return SECTIONS.flatMap((name, idx): Row => {
    const gap = s(idx === 0 ? '' : '  ');
    return idx === active
      ? [gap, s(` ${idx + 1} ${name} `, 'prefill_pill')]
      : [gap, s(`${idx + 1}`, 'keycap'), s(` ${name}`, 'muted')];
  });
}

export function Tools(props: PageProps<'tools'>) {
  const {place, state, status, refused, density, toggleDensity, back, tool, shell, toolResult, tunnels, memory} = props;
  const {columns, rows} = useWindowSize();
  const width = across(columns);
  const compact = isCompact(density, columns, rows);
  const [, redraw] = useReducer((c: number) => c + 1, 0);

  const activeFleet = state.fleets.find(f => f.location === place.fleet) ?? state.fleets[0];
  const defaultFile =
    activeFleet && activeFleet.location.endsWith('.yaml')
      ? activeFleet.location
      : 'narwhal-fleet.yaml';
  const defaultHost =
    activeFleet && activeFleet.target !== 'local' && activeFleet.target !== 'ssh' && activeFleet.target !== 'kubernetes'
      ? activeFleet.target
      : '';
  const defaultRun =
    activeFleet && activeFleet.target === 'local' && activeFleet.location.startsWith('/')
      ? activeFleet.location
      : '';

  const held = (memory['tools:state'] ??= {
    section: 0,
    cursor: 0,
    editing: false,
    scroll: 0,
    confirmBundle: null,
    requestedPreviewSig: '',
    previewedSig: '',
    lastToolResult: null,
    filePath: defaultFile,
    comparePath: '',
    monitorFleet: activeFleet ? activeFleet.name.toLowerCase().replace(/[^a-z0-9._-]+/g, '-') : 'default',
    monitorRouter: activeFleet?.address || 'http://127.0.0.1:8000',
    targetsOut: 'runs/observability/mounts/prometheus/targets',
    tunnelHost: defaultHost,
    tunnelFleet: defaultFile,
    tunnelSpec: 'router',
    shellHost: defaultHost,
    shellFleet: defaultFile,
    shellRole: 'router',
    shellCommand: '',
    bundleRouter: activeFleet?.address || 'http://127.0.0.1:8000',
    bundleOut: './narwhal-bundle',
    bundleRun: defaultRun,
    bundleIncludeRequests: false,
    completionShell: 'bash',
  } satisfies ToolsMemory) as ToolsMemory;

  useEffect(() => {
    if (place.section && SECTION_INDEX[place.section] !== undefined) {
      held.section = SECTION_INDEX[place.section]!;
      held.cursor = 0;
      held.scroll = 0;
      redraw();
    }
  }, [place.section]);

  const bundleSig = JSON.stringify([
    held.bundleRouter,
    held.bundleOut,
    held.bundleRun,
    held.bundleIncludeRequests,
  ]);
  if (toolResult !== held.lastToolResult) {
    held.lastToolResult = toolResult;
    if (toolResult?.tool === 'bundle_preview' && toolResult.ok && held.requestedPreviewSig) {
      held.previewedSig = held.requestedPreviewSig;
    }
  }

  memory['asking'] = held.editing || held.confirmBundle !== null;

  const itemsFor = (sec: Section): Item[] => {
    if (sec === 0) {
      return [
        {kind: 'field', key: 'filePath', label: 'fleet file', help: 'NarwhalFleet YAML manifest or fleet.json'},
        {kind: 'field', key: 'comparePath', label: 'compare file', help: 'second YAML or JSON file for config diff'},
        {kind: 'action', id: 'validate', label: 'Validate file', note: 'check schema and line-numbered diagnostics'},
        {kind: 'action', id: 'inspect', label: 'Inspect file', note: 'show resolved target, model, SLOs, and settings'},
        {kind: 'action', id: 'diff', label: 'Compare files (diff)', note: 'list field differences between both files'},
      ];
    }
    if (sec === 1) {
      return [
        {kind: 'field', key: 'monitorFleet', label: 'fleet label', help: 'Compose monitoring project fleet label'},
        {kind: 'field', key: 'monitorRouter', label: 'router URL', help: 'router HTTP origin scraped by Prometheus'},
        {kind: 'action', id: 'observe_status', label: 'Check status', note: 'inspect stack state and Grafana URL'},
        {kind: 'action', id: 'observe_up', label: 'Start stack (observe up)', note: 'start Prometheus and Grafana'},
        {kind: 'action', id: 'observe_down', label: 'Stop stack (observe down)', note: 'stop and remove monitoring containers'},
        {kind: 'field', key: 'targetsOut', label: 'targets dir', help: 'Prometheus file_sd output directory for observe targets'},
        {kind: 'action', id: 'observe_targets', label: 'Write discovery targets (observe targets)', note: 'write router scrape targets JSON file'},
      ];
    }
    if (sec === 2) {
      return [
        {kind: 'field', key: 'tunnelHost', label: 'SSH host', help: 'SSH alias or user@host (leave empty to use fleet file)'},
        {kind: 'field', key: 'tunnelFleet', label: 'fleet / ns', help: 'NarwhalFleet YAML path or Kubernetes namespace when SSH host is empty'},
        {kind: 'field', key: 'tunnelSpec', label: 'service/port', help: 'router, grafana, prometheus, witness, all, or LOCAL:REMOTE'},
        {kind: 'action', id: 'tunnel_open', label: 'Open tunnel', note: 'stays open across screens until closed or quit'},
        ...tunnels.map(
          (tun): Item => ({
            kind: 'action',
            id: `close:${tun.id}`,
            label: `Close ${tun.id} (${tun.local_url})`,
            note: `${tun.service} -> ${tun.remote_target} [${tun.status}]`,
          }),
        ),
        ...(tunnels.length > 1 ? [{kind: 'action', id: 'close:all', label: 'Close all tunnels', note: 'stop every active port forward'} as Item] : []),
      ];
    }
    if (sec === 3) {
      return [
        {kind: 'field', key: 'shellHost', label: 'SSH host', help: 'SSH alias or user@host (leave empty to use fleet file + role)'},
        {kind: 'field', key: 'shellFleet', label: 'fleet file', help: 'NarwhalFleet YAML manifest for role lookup'},
        {kind: 'field', key: 'shellRole', label: 'host role', help: 'router, standby-router, or engine-N'},
        {kind: 'field', key: 'shellCommand', label: 'command', help: 'optional remote command (empty opens interactive login shell)'},
        {kind: 'action', id: 'open_shell', label: 'Open interactive host shell', note: 'suspends app TTY and returns here on exit'},
      ];
    }
    if (sec === 4) {
      return [
        {kind: 'field', key: 'bundleRouter', label: 'router URL', help: 'router HTTP URL for /health, /narwhal/state, and /metrics'},
        {kind: 'field', key: 'bundleOut', label: 'output dir', help: 'new directory path to create on confirmation'},
        {kind: 'field', key: 'bundleRun', label: 'run dir', help: 'optional local run directory whose logs and artifacts to include'},
        {kind: 'toggle', key: 'bundleIncludeRequests', label: 'requests', help: 'include prompts and request journal files'},
        {kind: 'action', id: 'bundle_preview', label: 'Preview support bundle', note: 'inspect files and redactions before writing'},
        {kind: 'action', id: 'bundle_write', label: 'Write support bundle', note: 'confirm and write redacted bundle to disk'},
      ];
    }
    return [
      {kind: 'choice', key: 'completionShell', label: 'shell', choices: COMPLETION_CHOICES},
      {kind: 'action', id: 'completion_generate', label: 'Generate / install completion', note: 'run narwhal completion for the selected shell'},
    ];
  };

  const items = itemsFor(held.section);
  held.cursor = clamp(held.cursor, items.length);
  const current = items[held.cursor]!;

  const runAction = (id: string) => {
    held.scroll = 0;
    const fleetLoc = activeFleet?.location;
    if (id === 'validate') tool('config_validate', {path: held.filePath}, fleetLoc);
    else if (id === 'inspect') tool('config_inspect', {path: held.filePath}, fleetLoc);
    else if (id === 'diff') tool('config_diff', {left: held.filePath, right: held.comparePath}, fleetLoc);
    else if (id === 'observe_status') tool('observe_status', {fleet_name: held.monitorFleet}, fleetLoc);
    else if (id === 'observe_up') tool('observe_up', {fleet_name: held.monitorFleet, router_urls: held.monitorRouter}, fleetLoc);
    else if (id === 'observe_down') tool('observe_down', {fleet_name: held.monitorFleet}, fleetLoc);
    else if (id === 'observe_targets') {
      tool(
        'observe_targets',
        {router_urls: held.monitorRouter, fleet_name: held.monitorFleet, output_dir: held.targetsOut},
        fleetLoc,
      );
    } else if (id === 'completion_generate') {
      tool('completion_generate', {shell: held.completionShell}, fleetLoc);
    } else if (id === 'tunnel_open') {
      const spec = held.tunnelSpec.trim();
      const isPort = /^\d*:\d+$/.test(spec) || /^\d+$/.test(spec);
      const hostTrim = held.tunnelHost.trim();
      const fleetOrNs = held.tunnelFleet.trim();
      const isNamespace = !hostTrim && K8S_NAMESPACE.test(fleetOrNs);
      tool(
        'tunnel_open',
        {
          host: hostTrim,
          fleet_path: isNamespace ? '' : fleetOrNs,
          ...(isNamespace ? {namespace: fleetOrNs} : {}),
          service: isPort ? 'router' : spec || 'router',
          forward: isPort ? spec : '',
        },
        fleetLoc,
      );
    } else if (id.startsWith('close:')) {
      tool('tunnel_close', {id: id.slice(6)}, fleetLoc);
    } else if (id === 'open_shell') {
      shell(
        {
          host: held.shellHost,
          fleet_path: held.shellFleet,
          role: held.shellRole,
          command: held.shellCommand,
        },
        fleetLoc,
      );
    } else if (id === 'bundle_preview') {
      held.requestedPreviewSig = bundleSig;
      tool(
        'bundle_preview',
        {
          router: held.bundleRouter,
          out: held.bundleOut,
          run: held.bundleRun,
          include_request_content: held.bundleIncludeRequests,
        },
        fleetLoc,
      );
    } else if (id === 'bundle_write') {
      if (held.previewedSig !== bundleSig) {
        held.requestedPreviewSig = bundleSig;
        tool(
          'bundle_preview',
          {
            router: held.bundleRouter,
            out: held.bundleOut,
            run: held.bundleRun,
            include_request_content: held.bundleIncludeRequests,
          },
          fleetLoc,
        );
      } else {
        held.confirmBundle = 'cancel';
      }
    }
  };

  usePress((input, key) => {
    if (held.confirmBundle !== null) {
      if (key.escape || input === 'n') {
        held.confirmBundle = null;
      } else if (key.leftArrow || key.rightArrow || key.tab || input === 'h' || input === 'l') {
        held.confirmBundle = held.confirmBundle === 'cancel' ? 'confirm' : 'cancel';
      } else if (input === 'y') {
        held.confirmBundle = null;
        tool(
          'bundle_collect',
          {
            router: held.bundleRouter,
            out: held.bundleOut,
            run: held.bundleRun,
            include_request_content: held.bundleIncludeRequests,
          },
          activeFleet?.location,
        );
      } else if (key.return) {
        const picked = held.confirmBundle;
        held.confirmBundle = null;
        if (picked === 'confirm') {
          tool(
            'bundle_collect',
            {
              router: held.bundleRouter,
              out: held.bundleOut,
              run: held.bundleRun,
              include_request_content: held.bundleIncludeRequests,
            },
            activeFleet?.location,
          );
        }
      }
      redraw();
      return;
    }

    if (held.editing && current.kind === 'field') {
      const currentVal = String(held[current.key] ?? '');
      if (key.escape || key.return) {
        held.editing = false;
      } else if (key.backspace || key.delete) {
        (held[current.key] as string) = [...currentVal].slice(0, -1).join('');
      } else if (key.ctrl && input === 'u') {
        (held[current.key] as string) = '';
      } else if (input && !key.ctrl && !key.meta) {
        (held[current.key] as string) = currentVal + input.replace(/\p{Cc}/gu, '');
      }
      redraw();
      return;
    }

    if (key.escape) {
      back();
      return;
    }
    if (/^[1-6]$/.test(input)) {
      held.section = (Number(input) - 1) as Section;
      held.cursor = 0;
      held.scroll = 0;
    } else if (key.leftArrow || input === '[') {
      held.section = ((held.section + 5) % 6) as Section;
      held.cursor = 0;
      held.scroll = 0;
    } else if (key.rightArrow || input === ']') {
      held.section = ((held.section + 1) % 6) as Section;
      held.cursor = 0;
      held.scroll = 0;
    } else if (key.upArrow || input === 'k') {
      held.cursor = clamp(held.cursor - 1, items.length);
    } else if (key.downArrow || input === 'j' || key.tab) {
      held.cursor = key.tab ? (held.cursor + 1) % items.length : clamp(held.cursor + 1, items.length);
    } else if (key.pageUp) {
      held.scroll = Math.max(0, held.scroll - 6);
    } else if (key.pageDown) {
      held.scroll += 6;
    } else if (input === 'v') {
      toggleDensity();
    } else if (input === ' ' && current.kind === 'choice') {
      const idx = current.choices.findIndex(([v]) => v === held[current.key]);
      held[current.key] = current.choices[(Math.max(0, idx) + 1) % current.choices.length]![0];
    } else if (key.return) {
      if (current.kind === 'field') held.editing = true;
      else if (current.kind === 'choice') {
        const idx = current.choices.findIndex(([v]) => v === held[current.key]);
        held[current.key] = current.choices[(Math.max(0, idx) + 1) % current.choices.length]![0];
      } else if (current.kind === 'toggle') {
        held.bundleIncludeRequests = !held.bundleIncludeRequests;
      } else runAction(current.id);
    }
    redraw();
  });

  const top: Row[] = [
    [
      s('Narwhal  ', 'brand'),
      s('Tools  ', 'strong'),
      ...(tunnels.length > 0 ? [s(`${tunnels.length} active tunnel(s)  `, 'ok')] : []),
      ...(activeFleet ? [s(`fleet ${activeFleet.name}`, 'muted')] : []),
    ],
    sectionTabs(held.section),
  ];

  const controlRows: Row[] = items.map((item, idx): Row => {
    const on = idx === held.cursor;
    const lead = s(on ? glyph.cursor() : '  ', 'info');
    if (item.kind === 'field') {
      const val = String(held[item.key] ?? '');
      const activeEdit = on && held.editing;
      return [
        lead,
        s(item.label.padEnd(14), on ? 'chosen' : 'strong'),
        s(val || (activeEdit ? '' : `<${item.help}>`), val ? '' : 'muted'),
        s(activeEdit ? glyph.caret() : ''),
      ];
    }
    if (item.kind === 'toggle') {
      const enabled = held.bundleIncludeRequests;
      return [
        lead,
        s(item.label.padEnd(14), on ? 'chosen' : 'strong'),
        s(enabled ? '[x] yes' : '[ ] no', enabled ? 'warn' : 'muted'),
        s(`   ${item.help}`, 'muted'),
      ];
    }
    if (item.kind === 'choice') {
      const val = held[item.key];
      const note = item.choices.find(([v]) => v === val)?.[1] ?? '';
      return [
        lead,
        s(item.label.padEnd(14), on ? 'chosen' : 'strong'),
        s(val, 'info'),
        s(`   ${note}`, 'muted'),
      ];
    }
    return [
      lead,
      s(`[ ${item.label} ]`, on ? 'chosen' : 'info'),
      s(`  ${item.note}`, 'muted'),
    ];
  });

  const tunnelSummaryRows: Row[] =
    tunnels.length > 0 && held.section !== 2
      ? [
          [
            s('Active tunnels: ', 'info'),
            s(tunnels.map(t => `${t.service} ${t.local_url}`).join('  '), 'ok'),
          ],
        ]
      : [];

  const resultRows: Row[] = toolResult
    ? toolResult.rows.map(row => row.map(([text, token]) => s(text, token)))
    : held.section === 2 && tunnels.length === 0
      ? [[s('No active service tunnels.', 'muted')]]
      : [];

  const room = bodyRoom(rows, top.length, compact);
  const availForResult = Math.max(1, room - controlRows.length - tunnelSummaryRows.length - (compact ? 0 : 1));
  const maxScroll = Math.max(0, resultRows.length - availForResult);
  held.scroll = Math.min(held.scroll, maxScroll);
  const slicedResult =
    resultRows.length > availForResult
      ? [
          ...resultRows.slice(held.scroll, held.scroll + Math.max(1, availForResult - 1)),
          extent(held.scroll, Math.max(1, availForResult - 1), resultRows.length, 'lines'),
        ]
      : resultRows;

  const body: Row[] = [
    ...controlRows,
    ...tunnelSummaryRows,
    ...(!compact && slicedResult.length > 0 ? [[]] : []),
    ...slicedResult,
  ];

  const mark = glyph.cursor().trim();
  const footFirst: Row =
    held.confirmBundle !== null
      ? [
          s(`Write redacted support bundle to ${held.bundleOut}?  `, 'warn'),
          held.confirmBundle === 'cancel' ? s(`[${mark} Cancel ]`, 'chosen') : s('  Cancel  ', 'muted'),
          s('  '),
          held.confirmBundle === 'confirm' ? s(`[${mark} Write bundle ]`, 'warn') : s('  Write bundle  ', 'muted'),
        ]
      : held.editing && current.kind === 'field'
        ? [s(`Editing ${current.label}: ${current.help}`, 'info')]
        : [
            s(
              current.kind === 'action'
                ? current.note
                : current.kind === 'choice'
                  ? `${current.label}: ${current.choices.find(([v]) => v === held[current.key])?.[1] ?? ''}`
                  : `${current.label}: ${current.help}`,
              'muted',
            ),
          ];

  const keys: [string, string][] = held.editing
    ? [['enter/esc', 'done'], ['ctrl+u', 'clear']]
    : held.confirmBundle !== null
      ? [['tab/arrows', 'choose'], ['enter', 'select'], ['esc', 'cancel']]
      : [
          ['1-6/[ ]', 'tool'],
          [glyph.up(), 'select'],
          ['enter', current.kind === 'field' ? 'edit' : current.kind === 'choice' ? 'change' : 'run'],
          ['v', compact ? 'comfortable' : 'compact'],
          ['esc', 'back'],
          ['q', 'quit'],
        ];

  const secondFoot: Row[] =
    refused && held.confirmBundle === null
      ? wrap(refused, 'bad', width, 1)
      : status && held.confirmBundle === null
        ? [[s(status, 'info')]]
        : [hints(keys, width)];

  return (
    <Frame
      path={['narwhal', 'tools', SECTIONS[held.section]!.toLowerCase()]}
      top={top}
      body={body}
      foot={[footFirst, ...secondFoot]}
      compact={compact}
    />
  );
}
