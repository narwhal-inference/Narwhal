import {useWindowSize} from 'ink';
import {useEffect, useReducer} from 'react';
import {across, bodyRoom, clip, extent, Frame, glyph, hints, type Row, s, wrap} from '../draw.js';
import {clamp, isCompact, type PageProps, usePress} from '../nav.js';
import type {AppDefaults, Fleet} from '../protocol.js';

type ChoiceOption = [value: string, note: string];

type FieldSpec =
  | {kind: 'choice'; key: string; label: string; choices: ChoiceOption[]}
  | {kind: 'field'; key: string; label: string; help: string}
  | {kind: 'toggle'; key: string; label: string; help: string};

type FormSpec = {
  id: string;
  short: string;
  summary: string;
  loadsFleet: (vals: Record<string, string>) => boolean;
  defaults: (appDefaults: AppDefaults, activeFleet?: Fleet) => Record<string, string>;
  fields: (appDefaults: AppDefaults, fleets: Fleet[], vals: Record<string, string>) => FieldSpec[];
  preview: (vals: Record<string, string>) => string;
};

const q = (v: string) => (/^[A-Za-z0-9_./:@,=-]+$/.test(v) ? v : `'${v.replace(/'/g, "'\\''")}'`);

function cardChoices(defaults: AppDefaults): ChoiceOption[] {
  return [
    ...defaults.cards.map((c): ChoiceOption => [c.slug, c.note]),
    ...defaults.workspace_cards.map((p): ChoiceOption => [p, `workspace profile card ${p}`]),
  ];
}

const SHAPE_CHOICES: ChoiceOption[] = [
  ['phase-shift', 'alternating prefill-heavy and decode-heavy demand phases'],
  ['steady', 'constant Poisson request rate with balanced prompt and reply lengths'],
  ['prefill-heavy', 'long prompts and short replies stressing prefill throughput'],
  ['decode-heavy', 'short prompts and long streaming replies stressing decode slots'],
  ['agentic', 'multi-turn shared-prefix bursts modelling tool-use agents'],
  ['burst', 'sharp arrival spike over a quiet baseline'],
];

const WHAT_IF_MODES: ChoiceOption[] = [
  ['standard', 'compare adaptive role switching against fixed prefill/decode splits'],
  ['find-min-engines', 'find smallest engine count meeting 95% SLO attainment'],
  ['cliff', 'sweep arrival-rate multipliers to locate capacity saturation cliff'],
  ['compare', 'compare bundled profile cards on equal total GPUs'],
  ['elastic', 'simulate demand-driven autoscaling pool between min and max engines'],
];

export const MEASURE_FORMS: FormSpec[] = [
  {
    id: 'what-if',
    short: 'what-if',
    summary: 'Replay workload shapes or traces against verified profile cards offline.',
    loadsFleet: () => false,
    defaults: d => ({
      card: d.cards[0]?.slug ?? '',
      mode: 'standard',
      shape: 'phase-shift',
      trace: '',
      engines: '8',
      ttft_s: '2.0',
      tpot_s: '0.045',
      rate_scale: '1.0',
      transport: '(card default)',
      fleet_out: '',
      target: 'kubernetes',
      html_out: '',
    }),
    fields: (d, _fl, vals) => [
      {kind: 'choice', key: 'card', label: 'profile card', choices: cardChoices(d)},
      {kind: 'choice', key: 'mode', label: 'study mode', choices: WHAT_IF_MODES},
      {kind: 'choice', key: 'shape', label: 'workload', choices: SHAPE_CHOICES},
      {kind: 'field', key: 'trace', label: 'trace file', help: 'optional JSONL or CSV trace overriding synthetic shape'},
      {kind: 'field', key: 'engines', label: 'engines', help: 'simulated engine count from 2 to 64'},
      {kind: 'field', key: 'ttft_s', label: 'TTFT SLO (s)', help: 'time-to-first-token target in seconds'},
      {kind: 'field', key: 'tpot_s', label: 'TPOT SLO (s)', help: 'time-per-output-token target in seconds'},
      {kind: 'field', key: 'rate_scale', label: 'rate scale', help: 'arrival rate multiplier applied to trace or shape (default 1.0)'},
      {
        kind: 'choice',
        key: 'transport',
        label: 'KV transport',
        choices: [
          ['(card default)', 'use the handoff transport measured on the profile card'],
          ['ucx_rdma', 'simulate RDMA verbs handoff latency'],
          ['ucx_tcp', 'simulate TCP socket handoff latency'],
        ],
      },
      {kind: 'field', key: 'fleet_out', label: 'export fleet', help: 'optional NarwhalFleet YAML path to write'},
      ...(vals['fleet_out']?.trim()
        ? [
            {
              kind: 'choice',
              key: 'target',
              label: 'fleet target',
              choices: [
                ['kubernetes', 'Kubernetes NarwhalFleet manifest for --fleet-out'],
                ['ssh', 'SSH NarwhalFleet manifest for --fleet-out'],
              ],
            } as FieldSpec,
          ]
        : []),
      {kind: 'field', key: 'html_out', label: 'HTML report', help: 'optional self-contained offline HTML report path'},
    ],
    preview: v => {
      const p = ['narwhal', 'what-if'];
      if (v['card'] && v['card'] !== '(auto)') p.push('--card', q(v['card']));
      if (v['trace']?.trim()) p.push('--trace', q(v['trace'].trim()));
      else if (v['shape']) p.push('--shape', q(v['shape']));
      if (v['engines']?.trim()) p.push('--engines', q(v['engines'].trim()));
      if (v['ttft_s']?.trim()) p.push('--ttft-s', q(v['ttft_s'].trim()));
      if (v['tpot_s']?.trim()) p.push('--tpot-s', q(v['tpot_s'].trim()));
      const rs = v['rate_scale']?.trim();
      if (rs && rs !== '1' && rs !== '1.0') p.push('--rate-scale', q(rs));
      if (v['transport'] && v['transport'] !== '(card default)') p.push('--transport', q(v['transport']));
      if (v['mode'] === 'find-min-engines') p.push('--find-min-engines');
      else if (v['mode'] === 'cliff') p.push('--cliff');
      else if (v['mode'] === 'compare') p.push('--compare', 'all');
      else if (v['mode'] === 'elastic') p.push('--strategy', 'elastic');
      if (v['fleet_out']?.trim()) {
        p.push('--fleet-out', q(v['fleet_out'].trim()));
        if (v['target']?.trim()) p.push('--target', q(v['target'].trim()));
      }
      if (v['html_out']?.trim()) p.push('--html-out', q(v['html_out'].trim()));
      return p.join(' ');
    },
  },
  {
    id: 'trial prepare',
    short: 'trial prepare',
    summary: 'Probe a router for a seed completion and write a calibrated workload.json.',
    loadsFleet: () => true,
    defaults: (_d, fl) => ({
      base: fl?.address || 'http://127.0.0.1:8000',
      run: '',
      out: 'runs/trial-prep',
      input_tokens: '1024',
      output_tokens: '128',
      backend: '(auto)',
    }),
    fields: d => [
      {kind: 'field', key: 'base', label: 'router URL', help: 'router HTTP origin serving the model'},
      {kind: 'field', key: 'run', label: 'run dir', help: 'optional local or SSH run directory instead of router URL'},
      {kind: 'field', key: 'out', label: 'output dir', help: 'new directory where workload.json will be written'},
      {kind: 'field', key: 'input_tokens', label: 'input tokens', help: 'prompt tokens per trial request'},
      {kind: 'field', key: 'output_tokens', label: 'output tokens', help: 'generated tokens per trial request'},
      {
        kind: 'choice',
        key: 'backend',
        label: 'backend',
        choices: [
          ['(auto)', 'infer engine backend from fleet or template'],
          ...d.backends.map((b): ChoiceOption => [b, `calibrate token shapes for ${b}`]),
        ],
      },
    ],
    preview: v => {
      const p = ['narwhal', 'trial', 'prepare'];
      if (v['base']?.trim()) p.push('--base', q(v['base'].trim()));
      if (v['run']?.trim()) p.push('--run', q(v['run'].trim()));
      p.push('--out', q(v['out'] || 'runs/trial-prep'));
      if (v['input_tokens']) p.push('--input-tokens', q(v['input_tokens']));
      if (v['output_tokens']) p.push('--output-tokens', q(v['output_tokens']));
      if (v['backend'] && v['backend'] !== '(auto)') p.push('--backend', q(v['backend']));
      return p.join(' ');
    },
  },
  {
    id: 'trial run',
    short: 'trial run',
    summary: 'Send a prepared workload at a fixed rate against a router and measure SLO attainment.',
    loadsFleet: () => true,
    defaults: (_d, fl) => ({
      base: fl?.address || 'http://127.0.0.1:8000',
      workload: 'runs/trial-prep/workload.json',
      out: 'runs/trial-results',
      rate: '0.5',
      requests: '20',
      ttft: '2.0',
      tpot: '0.0333',
      attainment: '0.95',
    }),
    fields: () => [
      {kind: 'field', key: 'base', label: 'router URL', help: 'router HTTP origin receiving trial load'},
      {kind: 'field', key: 'workload', label: 'workload', help: 'workload.json path written by trial prepare'},
      {kind: 'field', key: 'out', label: 'output dir', help: 'new directory for summary.json and latencies'},
      {kind: 'field', key: 'rate', label: 'rate (req/s)', help: 'offered arrival rate in requests per second'},
      {kind: 'field', key: 'requests', label: 'requests', help: 'total number of requests to send'},
      {kind: 'field', key: 'ttft', label: 'TTFT SLO (s)', help: 'first-token budget in seconds'},
      {kind: 'field', key: 'tpot', label: 'TPOT SLO (s)', help: 'inter-token budget in seconds'},
      {kind: 'field', key: 'attainment', label: 'attainment', help: 'required passing fraction in (0, 1]'},
    ],
    preview: v => {
      const p = ['narwhal', 'trial', 'run'];
      if (v['base']?.trim()) p.push('--base', q(v['base'].trim()));
      p.push('--workload', q(v['workload']?.trim() || 'workload.json'));
      p.push('--out', q(v['out']?.trim() || 'runs/trial-results'));
      if (v['rate']?.trim()) p.push('--rate', q(v['rate'].trim()));
      if (v['requests']?.trim()) p.push('--requests', q(v['requests'].trim()));
      if (v['ttft']?.trim()) p.push('--ttft', q(v['ttft'].trim()));
      if (v['tpot']?.trim()) p.push('--tpot', q(v['tpot'].trim()));
      if (v['attainment']?.trim()) p.push('--attainment', q(v['attainment'].trim()));
      return p.join(' ');
    },
  },
  {
    id: 'profile sweep',
    short: 'profile sweep',
    summary: 'Measure prefill and decode curves on running engines into a profile store.',
    loadsFleet: () => true,
    defaults: (_d, fl) => ({
      fleet: fl && fl.target === 'local' ? `${fl.location}/fleet.json` : 'fleet.json',
      out: 'profiles.json',
      only: '',
      router_url: fl?.address || '',
      no_router: fl?.address ? 'false' : 'true',
      prefill_lens: '256,1024',
      decode_concurrency: '1,4',
      decode_input_lens: '256,1024',
      overwrite: 'true',
    }),
    fields: () => [
      {kind: 'field', key: 'fleet', label: 'fleet JSON', help: 'router fleet.json file listing engine endpoints'},
      {kind: 'field', key: 'out', label: 'output store', help: 'output profiles.json path'},
      {kind: 'field', key: 'only', label: 'only engines', help: 'optional comma-separated engine IDs to sweep'},
      {kind: 'field', key: 'router_url', label: 'router URL', help: 'router URL used to verify drained state'},
      {kind: 'toggle', key: 'no_router', label: 'no router', help: 'sweep standalone engines when no router is running'},
      {kind: 'field', key: 'prefill_lens', label: 'prefill lens', help: 'comma-separated prompt token lengths'},
      {kind: 'field', key: 'decode_concurrency', label: 'concurrency', help: 'comma-separated decode stream counts'},
      {kind: 'field', key: 'decode_input_lens', label: 'decode lens', help: 'comma-separated decode input token counts'},
      {kind: 'toggle', key: 'overwrite', label: 'overwrite', help: 'replace existing profile store and samples'},
    ],
    preview: v => {
      const p = ['narwhal', 'profile', 'sweep', '--fleet', q(v['fleet'] || 'fleet.json')];
      if (v['out']?.trim()) p.push('--out', q(v['out'].trim()));
      if (v['only']?.trim()) {
        for (const item of v['only'].split(',').map(s => s.trim()).filter(Boolean)) {
          p.push('--only', q(item));
        }
      }
      if (v['router_url']?.trim()) p.push('--router-url', q(v['router_url'].trim()));
      else if (v['no_router'] === 'true') p.push('--no-router');
      if (v['prefill_lens']?.trim()) p.push('--prefill-lens', q(v['prefill_lens'].trim()));
      if (v['decode_concurrency']?.trim()) p.push('--decode-concurrency', q(v['decode_concurrency'].trim()));
      if (v['decode_input_lens']?.trim()) p.push('--decode-input-lens', q(v['decode_input_lens'].trim()));
      if (v['overwrite'] === 'true') p.push('--overwrite');
      return p.join(' ');
    },
  },
  {
    id: 'profile refit',
    short: 'refit',
    summary: 'Refit prefill and decode curves offline from a saved sample sidecar.',
    loadsFleet: () => false,
    defaults: () => ({fleet: 'fleet.json', samples: 'profiles.samples.json', out: 'profiles.refit.json'}),
    fields: () => [
      {kind: 'field', key: 'fleet', label: 'fleet JSON', help: 'router fleet.json file'},
      {kind: 'field', key: 'samples', label: 'samples', help: 'saved sample sidecar JSON path'},
      {kind: 'field', key: 'out', label: 'output store', help: 'output profile store JSON path'},
    ],
    preview: v =>
      `narwhal profile refit --fleet ${q(v['fleet'] || 'fleet.json')} --samples ${q(v['samples'] || 'profiles.samples.json')} --out ${q(v['out'] || 'profiles.refit.json')}`,
  },
  {
    id: 'profile merge',
    short: 'merge',
    summary: 'Merge one or more measured profile stores into a single fleet store.',
    loadsFleet: () => false,
    defaults: () => ({fleet: 'fleet.json', stores: 'profiles-a.json,profiles-b.json', out: 'profiles.merged.json'}),
    fields: () => [
      {kind: 'field', key: 'fleet', label: 'fleet JSON', help: 'router fleet.json file'},
      {kind: 'field', key: 'stores', label: 'input stores', help: 'comma-separated measured profile store paths'},
      {kind: 'field', key: 'out', label: 'output store', help: 'merged output profile store path'},
    ],
    preview: v => {
      const stores = (v['stores'] || 'profiles.json')
        .split(',')
        .map(s => s.trim())
        .filter(Boolean)
        .flatMap(st => ['--store', q(st)]);
      return ['narwhal', 'profile', 'merge', '--fleet', q(v['fleet'] || 'fleet.json'), ...stores, '--out', q(v['out'] || 'profiles.merged.json')].join(' ');
    },
  },
  {
    id: 'profile copy',
    short: 'copy',
    summary: 'Copy a measured profile from one engine to another engine of identical hardware.',
    loadsFleet: () => false,
    defaults: () => ({fleet: 'fleet.json', copy_from: 'n1', to_engine: 'n2', out: 'profiles.json'}),
    fields: () => [
      {kind: 'field', key: 'fleet', label: 'fleet JSON', help: 'router fleet.json file'},
      {kind: 'field', key: 'copy_from', label: 'from engine', help: 'source engine ID with a measured profile'},
      {kind: 'field', key: 'to_engine', label: 'to engine', help: 'target engine ID of matching generation'},
      {kind: 'field', key: 'out', label: 'output store', help: 'output profile store JSON path'},
    ],
    preview: v =>
      `narwhal profile copy --fleet ${q(v['fleet'] || 'fleet.json')} --from ${q(v['copy_from'] || 'n1')} --to ${q(v['to_engine'] || 'n2')} --out ${q(v['out'] || 'profiles.json')}`,
  },
  {
    id: 'card export',
    short: 'card export',
    summary: 'Export a redacted, sample-verified portable profile card from a fleet profile store.',
    loadsFleet: () => false,
    defaults: () => ({fleet: 'fleet.json', out: 'exported.card.json', only: '', gpu_model: '', gpu_memory_gib: ''}),
    fields: () => [
      {kind: 'field', key: 'fleet', label: 'fleet JSON', help: 'router fleet.json pointing to profiles and samples'},
      {kind: 'field', key: 'out', label: 'output card', help: 'destination .card.json path'},
      {kind: 'field', key: 'only', label: 'engine ID', help: 'optional engine ID to export'},
      {kind: 'field', key: 'gpu_model', label: 'GPU model', help: 'optional public GPU model label'},
      {kind: 'field', key: 'gpu_memory_gib', label: 'GPU memory', help: 'optional per-GPU memory in GiB'},
    ],
    preview: v => {
      const p = ['narwhal', 'card', 'export', '--fleet', q(v['fleet'] || 'fleet.json'), '--out', q(v['out'] || 'exported.card.json')];
      if (v['only']?.trim()) p.push('--only', q(v['only'].trim()));
      if (v['gpu_model']?.trim()) p.push('--gpu-model', q(v['gpu_model'].trim()));
      if (v['gpu_memory_gib']?.trim()) p.push('--gpu-memory-gib', q(v['gpu_memory_gib'].trim()));
      return p.join(' ');
    },
  },
  {
    id: 'card verify',
    short: 'card verify',
    summary: 'Refit curve samples and check GPU roofline bounds on CPU without a fleet.',
    loadsFleet: () => false,
    defaults: d => ({card: d.workspace_cards[0] ?? 'exported.card.json'}),
    fields: () => [
      {kind: 'field', key: 'card', label: 'card file', help: 'path to the .card.json file to verify'},
    ],
    preview: v => `narwhal card verify --card ${q(v['card'] || 'exported.card.json')}`,
  },
  {
    id: 'card list',
    short: 'card list',
    summary: 'List all bundled sample-verified hardware profile cards shipped with Narwhal.',
    loadsFleet: () => false,
    defaults: () => ({}),
    fields: () => [],
    preview: () => 'narwhal card list',
  },
];

export const DIAGNOSE_FORMS: FormSpec[] = [
  {
    id: 'doctor',
    short: 'doctor',
    summary: 'Check workstation prerequisites, fleet manifests, permissions, and cluster readiness.',
    loadsFleet: () => false,
    defaults: () => ({target: '(auto)', fleet: '', run: '', namespace: '', fix: 'false'}),
    fields: () => [
      {
        kind: 'choice',
        key: 'target',
        label: 'target',
        choices: [
          ['(auto)', 'infer deployment target from workspace files'],
          ['local', 'check local workstation ports, disk space, and runs/dev manifest'],
          ['ssh', 'check SSH client, known_hosts, manifest, and mode-0600 secrets'],
          ['kubernetes', 'check kubectl connectivity, CRD presence, and namespace'],
        ],
      },
      {kind: 'field', key: 'fleet', label: 'fleet file', help: 'optional NarwhalFleet YAML manifest to check'},
      {kind: 'field', key: 'run', label: 'run dir', help: 'optional local or deployment run directory'},
      {kind: 'field', key: 'namespace', label: 'namespace', help: 'optional Kubernetes namespace'},
      {kind: 'toggle', key: 'fix', label: 'apply fixes', help: 'repair mode-0600 permissions and missing dev manifest'},
    ],
    preview: v => {
      const p = ['narwhal', 'doctor'];
      if (v['target'] && v['target'] !== '(auto)') p.push('--target', q(v['target']));
      if (v['fleet']?.trim()) p.push('--fleet', q(v['fleet'].trim()));
      if (v['run']?.trim()) p.push('--run', q(v['run'].trim()));
      if (v['namespace']?.trim()) p.push('--namespace', q(v['namespace'].trim()));
      if (v['fix'] === 'true') p.push('--fix');
      return p.join(' ');
    },
  },
  {
    id: 'check preflight',
    short: 'preflight',
    summary: 'Run preflight readiness gates on live engines, profiles, and KV handoff pairs.',
    loadsFleet: v => v['no_kv'] !== 'true',
    defaults: (_d, fl) => ({
      fleet: fl && fl.target === 'local' ? `${fl.location}/fleet.json` : 'fleet.json',
      ring: 'false',
      no_kv: 'false',
      repeats: '1',
      evidence_out: '',
    }),
    fields: () => [
      {kind: 'field', key: 'fleet', label: 'fleet JSON', help: 'router fleet.json file'},
      {kind: 'toggle', key: 'ring', label: 'ring topology', help: 'probe a ring of engine pairs instead of full mesh'},
      {kind: 'toggle', key: 'no_kv', label: 'skip KV probes', help: 'skip active HCA, produce, and consume KV probes'},
      {kind: 'field', key: 'repeats', label: 'KV repeats', help: 'number of KV probes per directed pair'},
      {kind: 'field', key: 'evidence_out', label: 'evidence out', help: 'optional JSON path to save directed KV evidence'},
    ],
    preview: v => {
      const p = ['narwhal', 'check', 'preflight', '--fleet', q(v['fleet'] || 'fleet.json')];
      if (v['ring'] === 'true') p.push('--ring');
      if (v['no_kv'] === 'true') p.push('--no-kv');
      if (v['repeats'] && v['repeats'] !== '1') p.push('--repeats', q(v['repeats']));
      if (v['evidence_out']?.trim()) p.push('--evidence-out', q(v['evidence_out'].trim()));
      return p.join(' ');
    },
  },
  {
    id: 'check calibrate',
    short: 'calibrate',
    summary: 'Measure first-token latency across directed engine pairs and write a calibration file.',
    loadsFleet: () => true,
    defaults: (_d, fl) => ({
      fleet: fl && fl.target === 'local' ? `${fl.location}/fleet.json` : 'fleet.json',
      input_tokens: '256,1024',
      observation_timeout_s: '20',
      out: 'calibration.json',
      samples: '5',
      router_url: fl?.address || '',
    }),
    fields: () => [
      {kind: 'field', key: 'fleet', label: 'fleet JSON', help: 'router fleet.json file'},
      {kind: 'field', key: 'input_tokens', label: 'input tokens', help: 'comma-separated prompt token lengths'},
      {kind: 'field', key: 'observation_timeout_s', label: 'timeout (s)', help: 'timeout in seconds per probe'},
      {kind: 'field', key: 'out', label: 'output JSON', help: 'destination calibration JSON path'},
      {kind: 'field', key: 'samples', label: 'samples', help: 'KV handoff samples per pair and input length'},
      {kind: 'field', key: 'router_url', label: 'router URL', help: 'optional router URL to verify drain state'},
    ],
    preview: v => {
      const p = [
        'narwhal',
        'check',
        'calibrate',
        '--fleet',
        q(v['fleet'] || 'fleet.json'),
        '--input-tokens',
        q(v['input_tokens'] || '256,1024'),
        '--observation-timeout-s',
        q(v['observation_timeout_s'] || '20'),
        '--out',
        q(v['out'] || 'calibration.json'),
      ];
      if (v['samples']) p.push('--samples', q(v['samples']));
      if (v['router_url']?.trim()) p.push('--router-url', q(v['router_url'].trim()));
      return p.join(' ');
    },
  },
  {
    id: 'check output',
    short: 'output',
    summary: 'Send coded prompts through the router and verify responses across two engines.',
    loadsFleet: () => true,
    defaults: (_d, fl) => ({
      fleet: fl && fl.target === 'local' ? `${fl.location}/fleet.json` : 'fleet.json',
      router_url: fl?.address || 'http://127.0.0.1:8000',
      journal: fl && fl.target === 'local' ? `${fl.location}/journal.jsonl` : 'journal.jsonl',
    }),
    fields: () => [
      {kind: 'field', key: 'fleet', label: 'fleet JSON', help: 'router fleet.json file'},
      {kind: 'field', key: 'router_url', label: 'router URL', help: 'router HTTP URL receiving coded prompts'},
      {kind: 'field', key: 'journal', label: 'journal file', help: 'request journal JSONL path'},
    ],
    preview: v =>
      `narwhal check output --fleet ${q(v['fleet'] || 'fleet.json')} --router-url ${q(v['router_url'] || 'http://127.0.0.1:8000')} --journal ${q(v['journal'] || 'journal.jsonl')}`,
  },
  {
    id: 'check verify-evidence',
    short: 'verify-evidence',
    summary: 'Verify saved directed KV evidence against fleet config, profiles, and live processes.',
    loadsFleet: () => false,
    defaults: (_d, fl) => ({
      fleet: fl && fl.target === 'local' ? `${fl.location}/fleet.json` : 'fleet.json',
      evidence: 'evidence.json',
    }),
    fields: () => [
      {kind: 'field', key: 'fleet', label: 'fleet JSON', help: 'router fleet.json file'},
      {kind: 'field', key: 'evidence', label: 'evidence JSON', help: 'saved directed KV evidence file'},
    ],
    preview: v =>
      `narwhal check verify-evidence --fleet ${q(v['fleet'] || 'fleet.json')} --evidence ${q(v['evidence'] || 'evidence.json')}`,
  },
];

type FormsMemory = {
  formIdx: number;
  cursor: number;
  editing: boolean;
  scroll: number;
  confirm: 'cancel' | 'confirm' | null;
  values: Record<string, Record<string, string>>;
};

function formTabs(specs: FormSpec[], active: number, width: number): Row {
  const row: Row = [];
  specs.forEach((spec, idx) => {
    const gap = idx === 0 ? '' : width < 100 ? ' ' : '  ';
    if (gap) row.push(s(gap));
    if (idx === active) row.push(s(` ${spec.short} `, 'prefill_pill'));
    else row.push(s(spec.short, 'muted'));
  });
  return row;
}

function FormSuite({
  title,
  crumb,
  specs,
  requestedForm,
  preset,
  props,
}: {
  title: string;
  crumb: string;
  specs: FormSpec[];
  requestedForm?: string;
  preset?: Record<string, string>;
  props: PageProps<'measure'> | PageProps<'diagnose'>;
}) {
  const {state, defaults, status, refused, density, toggleDensity, back, jobs, startJob, cancelJob, memory} = props;
  const {columns, rows} = useWindowSize();
  const width = across(columns);
  const compact = isCompact(density, columns, rows);
  const [, redraw] = useReducer((c: number) => c + 1, 0);

  const activeFleet = state.fleets[0];
  const slot = `forms:${crumb}`;
  const initialIdx = Math.max(0, specs.findIndex(f => f.id === requestedForm));
  const held = (memory[slot] ??= {
    formIdx: initialIdx,
    cursor: 0,
    editing: false,
    scroll: 0,
    confirm: null,
    values: {},
  } satisfies FormsMemory) as FormsMemory;

  useEffect(() => {
    if (requestedForm) {
      const idx = specs.findIndex(f => f.id === requestedForm);
      if (idx >= 0) {
        held.formIdx = idx;
        held.cursor = 0;
        held.scroll = 0;
      }
    }
    if (preset && requestedForm) {
      held.values[requestedForm] = {
        ...specs[held.formIdx]!.defaults(defaults, activeFleet),
        ...(held.values[requestedForm] ?? {}),
        ...preset,
      };
    }
    redraw();
  }, [requestedForm, preset]);

  memory['asking'] = held.editing || held.confirm !== null;

  const spec = specs[clamp(held.formIdx, specs.length)]!;
  const vals = (held.values[spec.id] ??= spec.defaults(defaults, activeFleet));
  const fields = spec.fields(defaults, state.fleets, vals);
  const totalControls = fields.length + 1; // +1 for Run button
  held.cursor = clamp(held.cursor, totalControls);
  const currentField = held.cursor < fields.length ? fields[held.cursor]! : null;
  const putsLoad = spec.loadsFleet(vals);
  const cliText = spec.preview(vals);

  const matchingJobs = jobs.filter(j => j.form === spec.id);
  const runningJobs = jobs.filter(j => j.state === 'running');
  const activeJob = matchingJobs[0] ?? jobs[0];

  const triggerRun = () => {
    held.scroll = 0;
    startJob(spec.id, {...vals}, activeFleet?.location);
  };

  const top: Row[] = [
    [
      s('Narwhal  ', 'brand'),
      s(`${title}  `, 'strong'),
      s(spec.summary, 'muted'),
      ...(runningJobs.length > 0 ? [s(`   ${runningJobs.length} background job(s) running`, 'warn')] : []),
    ],
    formTabs(specs, held.formIdx, width),
  ];
  const room = bodyRoom(rows, top.length, compact);
  const moveCursor = (next: number) => {
    held.cursor = next;
    const visible = Math.max(1, room - 1);
    if (held.cursor < held.scroll) held.scroll = held.cursor;
    else if (held.cursor >= held.scroll + visible) {
      held.scroll = held.cursor - Math.max(1, room - 2);
    }
  };

  usePress((input, key) => {
    if (held.confirm !== null) {
      if (key.escape || input === 'n') held.confirm = null;
      else if (key.leftArrow || key.rightArrow || key.tab || input === 'h' || input === 'l') {
        held.confirm = held.confirm === 'cancel' ? 'confirm' : 'cancel';
      } else if (input === 'y') {
        held.confirm = null;
        triggerRun();
      } else if (key.return) {
        const picked = held.confirm;
        held.confirm = null;
        if (picked === 'confirm') triggerRun();
      }
      redraw();
      return;
    }

    if (held.editing && currentField && currentField.kind === 'field') {
      const cur = vals[currentField.key] ?? '';
      if (key.escape || key.return) held.editing = false;
      else if (key.backspace || key.delete) vals[currentField.key] = [...cur].slice(0, -1).join('');
      else if (key.ctrl && input === 'u') vals[currentField.key] = '';
      else if (input && !key.ctrl && !key.meta) vals[currentField.key] = cur + input.replace(/\p{Cc}/gu, '');
      redraw();
      return;
    }

    if (key.escape) {
      back();
      return;
    }
    if (input === '[') {
      held.formIdx = (held.formIdx - 1 + specs.length) % specs.length;
      held.cursor = 0;
      held.scroll = 0;
    } else if (/^[1-9]$/.test(input) && Number(input) <= specs.length) {
      held.formIdx = Number(input) - 1;
      held.cursor = 0;
      held.scroll = 0;
    } else if (input === ']') {
      held.formIdx = (held.formIdx + 1) % specs.length;
      held.cursor = 0;
      held.scroll = 0;
    } else if (key.upArrow || input === 'k') {
      moveCursor(clamp(held.cursor - 1, totalControls));
    } else if (key.downArrow || input === 'j' || key.tab) {
      moveCursor(key.tab ? (held.cursor + 1) % totalControls : clamp(held.cursor + 1, totalControls));
    } else if (key.home) {
      moveCursor(0);
    } else if (key.end) {
      moveCursor(Math.max(0, totalControls - 1));
    } else if (key.leftArrow && currentField?.kind === 'choice' && currentField.choices.length > 0) {
      const pos = currentField.choices.findIndex(([v]) => v === vals[currentField.key]);
      vals[currentField.key] =
        currentField.choices[(Math.max(0, pos) - 1 + currentField.choices.length) % currentField.choices.length]![0];
    } else if ((key.rightArrow || input === ' ') && currentField?.kind === 'choice' && currentField.choices.length > 0) {
      const pos = currentField.choices.findIndex(([v]) => v === vals[currentField.key]);
      vals[currentField.key] = currentField.choices[(Math.max(0, pos) + 1) % currentField.choices.length]![0];
    } else if (input === ' ' && currentField?.kind === 'toggle') {
      vals[currentField.key] = vals[currentField.key] === 'true' ? 'false' : 'true';
    } else if (input === 'x' && activeJob?.state === 'running') {
      cancelJob(activeJob.id);
    } else if (key.pageUp) {
      held.scroll = Math.max(0, held.scroll - 6);
    } else if (key.pageDown) {
      held.scroll += 6;
    } else if (input === 'v') {
      toggleDensity();
    } else if (key.return) {
      if (!currentField) {
        if (putsLoad) held.confirm = 'cancel';
        else triggerRun();
      } else if (currentField.kind === 'field') {
        held.editing = true;
      } else if (currentField.kind === 'toggle') {
        vals[currentField.key] = vals[currentField.key] === 'true' ? 'false' : 'true';
      } else if (currentField.choices.length > 0) {
        const pos = currentField.choices.findIndex(([v]) => v === vals[currentField.key]);
        vals[currentField.key] = currentField.choices[(Math.max(0, pos) + 1) % currentField.choices.length]![0];
      }
    }
    redraw();
  });

  const fieldRows: Row[] = fields.map((field, idx): Row => {
    const on = idx === held.cursor;
    const lead = s(on ? glyph.cursor() : '  ', 'info');
    const val = vals[field.key] ?? '';
    if (field.kind === 'choice') {
      const note = field.choices.find(([v]) => v === val)?.[1] ?? '';
      return [
        lead,
        s(field.label.padEnd(16), on ? 'chosen' : 'strong'),
        s(clip(val || '-', 28).padEnd(28), 'info'),
        s(`  ${note}`, 'muted'),
      ];
    }
    if (field.kind === 'toggle') {
      const enabled = val === 'true';
      return [
        lead,
        s(field.label.padEnd(16), on ? 'chosen' : 'strong'),
        s(enabled ? '[x] yes' : '[ ] no', enabled ? 'ok' : 'muted'),
        s(`   ${field.help}`, 'muted'),
      ];
    }
    const ed = on && held.editing;
    return [
      lead,
      s(field.label.padEnd(16), on ? 'chosen' : 'strong'),
      s(val || (ed ? '' : `<${field.help}>`), val ? '' : 'muted'),
      s(ed ? glyph.caret() : ''),
    ];
  });

  const onRun = held.cursor === fields.length;
  const runNote = putsLoad
    ? 'puts live load on the target fleet (prompts for confirmation; runs in background)'
    : 'runs asynchronously in background while you navigate other screens';
  fieldRows.push([
    s(onRun ? glyph.cursor() : '  ', 'info'),
    s(`[ Run narwhal ${spec.id} ]`, onRun ? 'chosen' : putsLoad ? 'warn' : 'info'),
    s(`  ${runNote}`, 'muted'),
  ]);

  const cliRows: Row[] = wrap(`$ ${cliText}`, 'info', width, 2);

  const jobRows: Row[] = [];
  if (jobs.length > 0) {
    jobRows.push([
      s('Background jobs  ', 'strong'),
      ...jobs.slice(0, 4).flatMap((j, i): Row => [
        ...(i > 0 ? [s('  ')] : []),
        s(
          `[${j.id} ${j.form}: ${j.state} ${j.elapsed_s}s]`,
          j.state === 'running' ? 'warn' : j.state === 'done' ? 'ok' : 'bad',
        ),
      ]),
    ]);
  }
  if (activeJob) {
    for (const r of activeJob.rows) {
      jobRows.push(r.map(([txt, tok]) => s(txt, tok)));
    }
  }

  const allRows: Row[] = [...fieldRows, [], ...cliRows, ...(jobRows.length > 0 ? [[], ...jobRows] : [])];
  const visible = Math.max(1, room - 1);
  const maxScroll = allRows.length > room ? Math.max(0, allRows.length - visible) : 0;
  held.scroll = clamp(held.scroll, Math.max(1, maxScroll + 1));
  const body =
    allRows.length > room
      ? [
          ...allRows.slice(held.scroll, held.scroll + visible),
          extent(held.scroll, visible, allRows.length, 'lines'),
        ]
      : allRows;

  const mark = glyph.cursor().trim();
  const footFirst: Row =
    held.confirm !== null
      ? [
          s(`narwhal ${spec.id} sends live load to the fleet. Continue?  `, 'warn'),
          held.confirm === 'cancel' ? s(`[${mark} Cancel ]`, 'chosen') : s('  Cancel  ', 'muted'),
          s('  '),
          held.confirm === 'confirm' ? s(`[${mark} Run ${spec.id} ]`, 'warn') : s(`  Run ${spec.id}  `, 'muted'),
        ]
      : !currentField
        ? [s(runNote, putsLoad ? 'warn' : 'muted')]
        : currentField.kind === 'choice'
          ? [
              s(
                `${currentField.label}: ${currentField.choices.find(([v]) => v === vals[currentField.key])?.[1] ?? ''}`,
                'muted',
              ),
            ]
          : [s(`${currentField.label}: ${currentField.help}`, held.editing ? 'info' : 'muted')];

  const keys: [string, string][] = held.editing
    ? [['enter/esc', 'done'], ['ctrl+u', 'clear']]
    : held.confirm !== null
      ? [['tab/arrows', 'choose'], ['enter', 'select'], ['esc', 'cancel']]
      : [
          ['[ ]', 'command'],
          [glyph.up(), 'select'],
          ['enter', !currentField ? 'run' : currentField.kind === 'field' ? 'edit' : 'change'],
          ...(activeJob?.state === 'running' ? [['x', 'stop job'] as [string, string]] : []),
          ['pgup/pgdn', 'scroll'],
          ['esc', 'back'],
          ['q', 'quit'],
        ];

  const secondFoot: Row[] =
    refused && held.confirm === null
      ? wrap(refused, 'bad', width, 1)
      : status && held.confirm === null
        ? [[s(status, 'info')]]
        : [hints(keys, width)];

  return (
    <Frame
      path={['narwhal', crumb, spec.id]}
      top={top}
      body={body}
      foot={[footFirst, ...secondFoot]}
      compact={compact}
    />
  );
}

export function Measure(props: PageProps<'measure'>) {
  return (
    <FormSuite
      title="Measure"
      crumb="measure"
      specs={MEASURE_FORMS}
      requestedForm={props.place.form}
      preset={props.place.preset}
      props={props}
    />
  );
}

export function Diagnose(props: PageProps<'diagnose'>) {
  return (
    <FormSuite
      title="Diagnose"
      crumb="diagnose"
      specs={DIAGNOSE_FORMS}
      requestedForm={props.place.form}
      preset={props.place.preset}
      props={props}
    />
  );
}
