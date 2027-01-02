import fs from 'node:fs';
import readline from 'node:readline';

export const PROTOCOL = 1;

export type Style = {color?: string; backgroundColor?: string; bold?: boolean; dimColor?: boolean; underline?: boolean};
export type Segment = [text: string, token: string];
export type Look = {theme?: string; tokens: Record<string, Style>; emblem: Segment[][]; splash: Segment[][]; hero?: Segment[][]; ascii: boolean; muted: boolean};
export type Command = {name: string; summary: string; runs: boolean; changes: boolean; place?: Record<string, unknown>};
export type Area = {id: string; title: string; note: string; place?: Record<string, unknown>; commands: Command[]};

export type SettingsValues = {
  theme: 'auto' | 'dark' | 'light';
  density: 'auto' | 'comfortable' | 'compact';
  window_s: number;
  default_fleet: string;
};
export type SettingsState = {
  path: string;
  saved: SettingsValues;
  effective: SettingsValues;
  overrides: Record<string, string>;
};
export type TemplateInfo = {name: string; model: string; engines: number; direct: boolean};
export type CardInfo = {slug: string; label: string; note: string};
export type AppDefaults = {
  default_template: string;
  served_name: string;
  engine_count: number;
  port_base: number;
  start_note: string;
  templates: TemplateInfo[];
  backends: string[];
  default_backend: string;
  cards: CardInfo[];
  workspace_cards: string[];
  workspace_fleets: string[];
  workspace_traces: string[];
};

export type Hello = {
  type: 'hello';
  protocol: number;
  version: string;
  look: Look;
  settings?: SettingsState;
  defaults?: AppDefaults;
  initial?: Record<string, unknown>;
};
export type Areas = {type: 'areas'; areas: Area[]};
export type Series = (number | null)[];
export type Engine = {id: string; role: string; requests: number; state: string; roles: string; states: string};
export type RouterItem = {id: string; role: string; address: string; state: string; epoch: number | null};
export type TimelineEvent = {fleet: string; kind: string; engine: string; detail: string; age_s: number};
export type TunnelItem = {
  id: string;
  target: string;
  service: string;
  local_port: number;
  local_url: string;
  remote_port: number;
  remote_target: string;
  reassigned: boolean;
  active: boolean;
  status: string;
};
export type Spread = {p50: number | null; p95: number | null; series: Series; p50_series?: Series};
export type Rate = {value: number | null; series: Series};
export type Fleet = {
  name: string;
  location: string;
  address: string;
  model: string | null;
  slots: number | null;
  target: string;
  reach: boolean;
  step_s: number;
  command: string;
  reachable: boolean;
  waiting: boolean;
  trouble: string;
  error: string;
  silent_s: number | null;
  engines: Engine[];
  routers?: RouterItem[];
  events?: TimelineEvent[];
  switch_frames?: number[];
  figures: {ttft_s: Spread; tpot_s: Spread; requests_per_second: Rate; output_tokens_per_second: Rate} | null;
  slo?: {ttft_s: number | null; tpot_s: number | null};
  served?: number;
  failed?: number;
  unserved?: number;
  attainment?: number | null;
  switches?: number;
  lease?: {role: string | null; epoch: number | null} | null;
  recent?: {engine: string; to: string; age_s: number | null}[];
  controller?: string | null;
  window_s?: number | null;
};
export type State = {type: 'state'; searched: boolean; error: string; fleets: Fleet[]};
export type Ran = {type: 'ran'; name: string; status: number};
export type View = {type: 'view'; fleet: string; engine: string; name: string; rows: Segment[][]};
export type Saved = {type: 'saved'; name: string; location: string; error: string};
export type Acted = {type: 'acted'; action: string; fleet: string; engine: string; summary?: string; error: string};
export type ToolResult = {
  type: 'tool_result';
  tool: string;
  ok: boolean;
  summary: string;
  error: string;
  rows: Segment[][];
  data: Record<string, unknown>;
  tunnels: TunnelItem[];
};
export type DeployStage = {stage: string; state: string; detail: string};
export type DeployResult = {
  type: 'deploy_result';
  op: string;
  ok: boolean;
  summary: string;
  error: string;
  rows: Segment[][];
  data: Record<string, unknown>;
};
export type DeployProgress = {
  type: 'deploy_progress';
  running: boolean;
  ok: boolean;
  target: string;
  run: string;
  fleet_name?: string;
  router?: string;
  stages: DeployStage[];
  current_stage: string;
  failed_stage: string;
  failure_cause: string;
  stage_log: string[];
  can_resume: boolean;
  summary: string;
};
export type AskChunk = {type: 'ask_chunk'; turn_id: string; kind: 'text' | 'reasoning'; text: string};
export type AskDone = {
  type: 'ask_done';
  turn_id: string;
  cancelled: boolean;
  error: string;
  reply: string;
  reasoning: string;
  engines: {prefill: string | null; decode: string | null};
  ttft_s: number | null;
  tokens_per_second: number | null;
  output_tokens: number | null;
  reasoning_tokens: number | null;
  reasoning_seconds: number | null;
  cache_share: string | null;
  model: string | null;
  router: string;
  fleet?: string | null;
};
export type DemoStatus = {
  type: 'demo_status';
  running: boolean;
  note: string;
  requests: number;
  failed: number;
  error: string;
};
export type JournalFailure = {phase: string; iid: string; reason: string};
export type JournalRequestItem = {
  rid: string;
  terminal: string;
  prefill_iid: string;
  decode_iid: string;
  prefill_role: string;
  single_leg: boolean;
  lending: boolean;
  retried: boolean;
  attempts: number;
  input_len: number;
  output_len: number | null;
  cached_tokens: number;
  ttft_s: number | null;
  tpot_s: number | null;
  duration_s: number | null;
  timings: Record<string, number>;
  attempt_failures: JournalFailure[];
  error: string;
};
export type RouterFiguresFallback = {
  reachable: boolean;
  address: string;
  target: string;
  model: string | null;
  served: number;
  failed: number;
  unserved: number;
  attainment: number | null;
  switches: number;
  window_s: number | null;
  ttft_p50: number | null;
  ttft_p95: number | null;
  tpot_p50: number | null;
  tpot_p95: number | null;
  requests_per_second: number | null;
  output_tokens_per_second: number | null;
};
export type JournalResult = {
  type: 'journal_result';
  fleet: string;
  mode: 'file' | 'remote' | 'empty';
  filter: string;
  slow_ms: number;
  notice: string;
  remote_host?: string;
  files: string[];
  summary: Record<string, unknown> | null;
  requests: JournalRequestItem[];
  router_figures: RouterFiguresFallback | null;
};
export type JobItem = {
  id: string;
  form: string;
  command: string;
  state: 'running' | 'done' | 'failed' | 'cancelled';
  status: string;
  exit_code: number | null;
  elapsed_s: number;
  summary: string;
  error: string;
  rows: Segment[][];
  data: Record<string, unknown>;
};
export type JobState = {type: 'job_state'; jobs: JobItem[]; latest?: JobItem; error?: string};
export type SettingsUpdated = {type: 'settings'; settings: SettingsState; look: Look; error: string};

export type Incoming =
  | Hello
  | Areas
  | State
  | Ran
  | View
  | Saved
  | Acted
  | ToolResult
  | DeployResult
  | DeployProgress
  | AskChunk
  | AskDone
  | DemoStatus
  | JournalResult
  | JobState
  | SettingsUpdated;

export type Outgoing =
  | {type: 'ready'}
  | {type: 'run'; name: string; fleet?: string}
  | {type: 'view'; fleet: string; engine: string; name: string}
  | {type: 'save'; name: string; location: string}
  | {type: 'act'; action: string; fleet: string; engine: string; entry?: string; allow_outage?: boolean}
  | {type: 'tool'; tool: string; params: Record<string, unknown>; fleet?: string}
  | {type: 'shell'; params: Record<string, unknown>; fleet?: string}
  | {type: 'deploy'; op: string; params: Record<string, unknown>}
  | {type: 'deploy_run'; params: Record<string, unknown>}
  | {type: 'ask_send'; turn_id: string; fleet: string; messages: {role: string; content: string}[]; max_tokens: number}
  | {type: 'ask_cancel'; turn_id: string}
  | {type: 'demo_start'; fleet: string; phase_seconds: number; concurrency: number}
  | {type: 'demo_stop'}
  | {type: 'journal_query'; fleet: string; filter: string; slow_ms?: number; journal?: string}
  | {type: 'job_start'; form: string; params: Record<string, unknown>; fleet?: string}
  | {type: 'job_cancel'; id: string}
  | {type: 'settings_save'; params: Record<string, unknown>};

export type Link = {listen(handler: (message: Incoming) => void, closed: () => void): void; send(message: Outgoing): void};

export function pipes(reads: number, writes: number): Link {
  const lines = readline.createInterface({input: fs.createReadStream('', {fd: reads})});
  return {
    listen(handler, closed) {
      lines.on('line', line => handler(JSON.parse(line) as Incoming));
      lines.on('close', closed);
    },
    send(message) {
      try {
        fs.writeSync(writes, JSON.stringify(message) + '\n');
      } catch {
        process.exit(1);
      }
    },
  };
}
