import * as yaml from 'js-yaml';
import type {
  CliTool,
  ResourceConfig,
  RuleConfig,
  SessionSource,
  SkillConfig,
  TerminalSidecarConfig,
  WorkloadConfig,
} from '../models/volundr.model';

interface PresetYamlDoc {
  cli_tool?: string;
  workload_type?: string;
  model?: string | null;
  system_prompt?: string | null;
  resource_config?: Record<string, string | undefined>;
  terminal_sidecar?: { enabled: boolean; allowed_commands: string[] };
  skills?: Array<{ name: string; path?: string; inline?: string }>;
  rules?: Array<{ path?: string; inline?: string }>;
  env_secret_refs?: string[];
  source?:
    | { type: 'git'; repo: string; branch: string }
    | {
        type: 'local_mount';
        local_path?: string;
        paths: Array<{ host_path: string; mount_path: string; read_only: boolean }>;
      }
    | null;
  integration_ids?: string[];
  workload_config?: WorkloadConfig;
}

export interface PresetRuntimeFields {
  cliTool: CliTool;
  workloadType: string;
  model: string;
  systemPrompt: string;
  resourceConfig: ResourceConfig;
  terminalSidecar: TerminalSidecarConfig;
  skills: SkillConfig[];
  rules: RuleConfig[];
  envSecretRefs: string[];
  source: SessionSource | null;
  integrationIds: string[];
  workloadConfig: WorkloadConfig;
}

/** Keys a session create does not carry. Refused, so nothing typed is silently dropped. */
const UNAPPLIED_KEYS = ['env_vars', 'setup_scripts', 'mcp_servers'];

export function serializePresetYaml(fields: PresetRuntimeFields): string {
  const doc: PresetYamlDoc = {
    cli_tool: fields.cliTool,
    workload_type: fields.workloadType,
    model: fields.model || null,
    system_prompt: fields.systemPrompt || null,
    resource_config:
      Object.keys(fields.resourceConfig).length > 0 ? fields.resourceConfig : undefined,
    terminal_sidecar: {
      enabled: fields.terminalSidecar.enabled,
      allowed_commands: fields.terminalSidecar.allowedCommands,
    },
    skills: fields.skills.length > 0 ? fields.skills : undefined,
    rules: fields.rules.length > 0 ? fields.rules : undefined,
    env_secret_refs: fields.envSecretRefs.length > 0 ? fields.envSecretRefs : undefined,
    source: fields.source ?? undefined,
    integration_ids: fields.integrationIds.length > 0 ? fields.integrationIds : undefined,
    workload_config:
      Object.keys(fields.workloadConfig).length > 0 ? fields.workloadConfig : undefined,
  };

  return yaml.dump(JSON.parse(JSON.stringify(doc)), { lineWidth: 120, noRefs: true });
}

export function parsePresetYaml(yamlContent: string): Partial<PresetRuntimeFields> {
  if (!yamlContent.trim()) return {};

  const parsed = yaml.load(yamlContent) as PresetYamlDoc | null;
  if (!parsed || typeof parsed !== 'object') return {};

  const unapplied = UNAPPLIED_KEYS.filter((key) => key in parsed);
  if (unapplied.length > 0) {
    throw new Error(`A session does not take ${unapplied.join(', ')}. Remove to continue.`);
  }

  const result: Partial<PresetRuntimeFields> = {};

  if (parsed.cli_tool) result.cliTool = parsed.cli_tool as CliTool;
  if (parsed.workload_type) result.workloadType = parsed.workload_type;
  if (parsed.model !== undefined) result.model = parsed.model ?? '';
  if (parsed.system_prompt !== undefined) result.systemPrompt = parsed.system_prompt ?? '';
  if (parsed.resource_config) result.resourceConfig = parsed.resource_config;
  if (parsed.terminal_sidecar) {
    result.terminalSidecar = {
      enabled: parsed.terminal_sidecar.enabled,
      allowedCommands: parsed.terminal_sidecar.allowed_commands ?? [],
    };
  }
  if (parsed.skills) result.skills = parsed.skills;
  if (parsed.rules) result.rules = parsed.rules;
  if (parsed.env_secret_refs) result.envSecretRefs = parsed.env_secret_refs;
  if (parsed.source !== undefined) result.source = parsed.source as SessionSource | null;
  if (parsed.integration_ids) result.integrationIds = parsed.integration_ids;
  if (parsed.workload_config) result.workloadConfig = parsed.workload_config;

  return result;
}
