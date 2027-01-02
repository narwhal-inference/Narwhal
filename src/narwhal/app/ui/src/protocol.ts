import fs from 'node:fs';
import readline from 'node:readline';

export const PROTOCOL = 1;

export type Style = {color?: string; backgroundColor?: string; bold?: boolean; dimColor?: boolean; underline?: boolean};
export type Segment = [text: string, token: string];
export type Look = {theme?: string; tokens: Record<string, Style>; emblem: Segment[][]; splash: Segment[][]; hero?: Segment[][]; ascii: boolean; muted: boolean};
export type Command = {name: string; summary: string; runs: boolean; changes: boolean};
export type Area = {id: string; title: string; note: string; commands: Command[]};
export type Hello = {type: 'hello'; protocol: number; version: string; look: Look};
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
export type Incoming = Hello | Areas | State | Ran | View | Saved | Acted | ToolResult;
export type Outgoing =
  | {type: 'ready'}
  | {type: 'run'; name: string; fleet?: string}
  | {type: 'view'; fleet: string; engine: string; name: string}
  | {type: 'save'; name: string; location: string}
  | {type: 'act'; action: string; fleet: string; engine: string; entry?: string; allow_outage?: boolean}
  | {type: 'tool'; tool: string; params: Record<string, unknown>; fleet?: string}
  | {type: 'shell'; params: Record<string, unknown>; fleet?: string};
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
