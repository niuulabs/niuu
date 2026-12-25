/**
 * Domain types and pure helpers for the first-launch wizard.
 *
 * Mirrors the backend contract of `/api/v1/niuu/setup` (progress + host facts)
 * and the integrations catalog the wizard connects providers, git and
 * trackers through. No framework imports here.
 */

export interface SetupStepRecord {
  step: string;
  completedAt: string;
  data: Record<string, unknown>;
}

export interface SetupState {
  enabled: boolean;
  mode: string;
  completed: boolean;
  completedAt: string | null;
  steps: string[];
  completedSteps: SetupStepRecord[];
}

export interface GpuFacts {
  name: string;
  /** 0 when the GPU shares the system's memory instead of owning a pool. */
  memory_total_mib: number;
  driver_version: string;
  /** DGX Spark / Jetson: the accelerator memory is the host memory. */
  shares_system_memory?: boolean;
}

export interface HostFacts {
  hostname: string;
  os_name: string;
  os_version: string;
  arch: string;
  cpu_count: number;
  memory_total_bytes: number;
  docker_version: string;
  compose_version: string;
  nvidia_runtime: boolean;
  gpus: GpuFacts[];
  data_dir: string;
  disk_free_bytes: number;
  disk_total_bytes: number;
  /** How `niuu up` published the platform; empty/0 when not started through the CLI. */
  bind_host?: string;
  external_host?: string;
  port?: number;
  skuld_image?: string;
  checks?: HostCheck[];
}

// ---------------------------------------------------------------------------
// Stack changes (docker mode): what the wizard may stage and apply.
// ---------------------------------------------------------------------------

export interface VllmSettings {
  enabled: boolean;
  model: string;
  image: string;
  maxModelLen: number;
  gpuMemoryUtilization: number;
}

/** A model server the operator already runs, routed through the model gateway. */
export interface ModelServerSettings {
  enabled: boolean;
  baseUrl: string;
  models: string[];
  hasApiKey: boolean;
}

export interface StackSettings {
  bindHost: string;
  externalHost: string;
  port: number;
  projectName: string;
  skuldImage: string;
  vllm: VllmSettings;
  /** Sessions that may run at once on this host. */
  maxSessions: number;
  modelServer: ModelServerSettings;
  accessUrls: string[];
}

export interface ModelOption {
  id: string;
  model: string;
  name: string;
  description: string;
  weightGib: number;
  recommended: boolean;
  /** null when the host's accelerator memory is unknown. */
  fits: boolean | null;
  memoryNeededGib: number;
}

export interface StackView {
  current: StackSettings;
  /** Nested settings overrides not applied yet, e.g. `{docker: {bind_host: '0.0.0.0'}}`. */
  staged: Record<string, unknown>;
  effective: StackSettings;
  models: ModelOption[];
  acceleratorMemoryGib: number;
  hasStagedChanges: boolean;
}

/** Wizard-level keys accepted by `PUT /setup/stack`. */
export interface StackChanges {
  bind_host?: string;
  max_sessions?: number;
  vllm_enabled?: boolean;
  vllm_model?: string;
  vllm_max_model_len?: number;
  vllm_gpu_memory_utilization?: number;
  /** For a custom repository that ships model code; curated models set it themselves. */
  vllm_trust_remote_code?: boolean;
  model_server_enabled?: boolean;
  model_server_url?: string;
  model_server_models?: string[];
  model_server_api_key?: string;
}

export type ApplyState = 'idle' | 'applying' | 'applied' | 'failed';

/** How far a long step is; totalBytes is 0 when the size is unknown. */
export interface Progress {
  phase: 'pulling' | 'starting' | 'downloading' | 'loading' | 'warming' | 'serving' | string;
  detail: string;
  completedBytes: number;
  totalBytes: number;
}

export interface VllmStatus {
  state: 'absent' | 'starting' | 'ready' | 'failed' | string;
  detail: string;
  progress?: Progress | null;
}

export interface ApplyStatus {
  state: ApplyState;
  startedAt: string;
  detail: string;
  changes: Record<string, unknown>;
  vllm: VllmStatus | null;
  progress?: Progress | null;
}

/** One short completion sent to the local model, and what came back. */
export interface ModelTestResult {
  ok: boolean;
  model: string;
  reply: string;
  latencyMs: number;
  detail: string;
}

/** Percent for a progress bar, or null when the total is unknown. */
export function progressPercent(progress: Progress | null | undefined): number | null {
  if (!progress || progress.totalBytes <= 0) return null;
  return Math.max(
    0,
    Math.min(100, Math.round((progress.completedBytes / progress.totalBytes) * 100)),
  );
}

/** True while the local model is still on its way up and worth polling for. */
export function localModelPending(status: ApplyStatus | undefined): boolean {
  const state = status?.vllm?.state;
  return state === 'starting' || state === 'absent';
}

export const LOCAL_BIND_HOST = '127.0.0.1';
export const NETWORK_BIND_HOST = '0.0.0.0';

/** Memory kept free for the platform and sandboxes when judging what fits (GiB). */
export const SANDBOX_HEADROOM_GIB = 12;

export interface MemoryPlan {
  totalGib: number;
  modelGib: number;
  sandboxGib: number;
  freeGib: number;
  /** Percent widths for the meter, summing to at most 100. */
  modelPct: number;
  sandboxPct: number;
}

/** How the host's accelerator memory splits if *modelGib* of weights are loaded. */
export function memoryPlan(totalGib: number, modelGib: number): MemoryPlan {
  const model = Math.max(0, modelGib);
  const sandbox = model > 0 ? SANDBOX_HEADROOM_GIB : 0;
  const free = Math.max(0, totalGib - model - sandbox);
  const pct = (value: number) =>
    totalGib > 0 ? Math.min(100, Math.round((value / totalGib) * 100)) : 0;
  return {
    totalGib,
    modelGib: model,
    sandboxGib: sandbox,
    freeGib: free,
    modelPct: pct(model),
    sandboxPct: pct(sandbox),
  };
}

/** Human summary of a staged change set, for the finish step. */
export function describeStagedChanges(view: StackView | undefined): string[] {
  if (!view || !view.hasStagedChanges) return [];
  const lines: string[] = [];
  if (view.effective.bindHost !== view.current.bindHost) {
    lines.push(
      view.effective.bindHost === LOCAL_BIND_HOST
        ? 'Reachable from this machine only'
        : `Reachable from your network at ${view.effective.accessUrls[1] ?? view.effective.accessUrls[0]}`,
    );
  }
  const before = view.current.vllm;
  const after = view.effective.vllm;
  if (after.enabled !== before.enabled || after.model !== before.model) {
    lines.push(
      after.enabled ? `Serve ${after.model} locally with vLLM` : 'Stop serving a local model',
    );
  }
  if (view.effective.maxSessions !== view.current.maxSessions) {
    lines.push(`Run up to ${view.effective.maxSessions} sessions at once`);
  }
  const serverBefore = view.current.modelServer;
  const serverAfter = view.effective.modelServer;
  if (
    serverAfter.enabled !== serverBefore.enabled ||
    serverAfter.baseUrl !== serverBefore.baseUrl ||
    serverAfter.models.join(',') !== serverBefore.models.join(',')
  ) {
    const count = serverAfter.models.length;
    lines.push(
      serverAfter.enabled
        ? `Use your model server at ${serverAfter.baseUrl} (${count} model${count === 1 ? '' : 's'})`
        : 'Stop using your model server',
    );
  }
  return lines;
}

/** True when the page's own origin stops being served after the change. */
export function originLostAfterApply(view: StackView | undefined, origin: string): boolean {
  if (!view || !view.hasStagedChanges) return false;
  if (view.effective.bindHost === view.current.bindHost) return false;
  return !view.effective.accessUrls.some((url) => origin.startsWith(url));
}

// ---------------------------------------------------------------------------
// Provider panes: one pane per provider, with the ways to connect it.
// ---------------------------------------------------------------------------

export interface ProviderGroup {
  key: string;
  title: string;
  description: string;
  /** Entry connected with a pasted key or token, when the catalog has one. */
  keyEntry?: CatalogEntry;
  /** Entry connected by signing in through the provider, when the catalog has one. */
  signInEntry?: CatalogEntry;
  /** Ways to connect that exist as a product but not on this install. */
  unavailable: Array<{ label: string; reason: string }>;
  /** Tab labels, in the provider's own words. */
  signInLabel: string;
  keyLabel: string;
  /** Where the provider lets you create a key or token, when known. */
  keyHelpUrl?: string;
}

export type ConnectMode = 'signin' | 'key';

interface GroupSpec {
  key: string;
  title: string;
  description: string;
  keySlug?: string;
  signInSlug?: string;
  signInLabel?: string;
  keyLabel?: string;
  keyHelpUrl?: string;
  unavailable?: Array<{ label: string; reason: string }>;
}

const KEY_HELP_URLS: Record<string, string> = {
  anthropic: 'https://console.anthropic.com/settings/keys',
  openai: 'https://platform.openai.com/api-keys',
  xai: 'https://console.x.ai/',
  deepseek: 'https://platform.deepseek.com/api_keys',
  github: 'https://github.com/settings/tokens',
  gitlab: 'https://gitlab.com/-/user_settings/personal_access_tokens',
  jira: 'https://id.atlassian.com/manage-profile/security/api-tokens',
  linear: 'https://linear.app/settings/api',
};

function defaultKeyLabel(integrationType: string): string {
  return integrationType === 'source_control' ? 'Use a token' : 'Use an API key';
}

const GROUP_SPECS: readonly GroupSpec[] = [
  {
    key: 'anthropic',
    title: 'Anthropic · Claude',
    description: 'Claude Code sessions, agent judgment',
    keySlug: 'anthropic',
    signInSlug: 'claude-code',
    signInLabel: 'Sign in with your Claude subscription',
  },
  {
    key: 'openai',
    title: 'OpenAI · Codex',
    description: 'Codex sessions and GPT models',
    keySlug: 'openai',
    signInSlug: 'codex',
    signInLabel: 'Sign in with ChatGPT',
  },
  {
    key: 'xai',
    title: 'xAI · Grok',
    description: 'Grok Build sessions and Grok models through the model gateway',
    keySlug: 'xai',
    signInSlug: 'grok-build',
    signInLabel: 'Sign in with your X account',
  },
  {
    key: 'google',
    title: 'Google · Gemini',
    description: 'Gemini sessions with your Google AI Pro or Ultra account',
    signInSlug: 'antigravity',
    signInLabel: 'Sign in with Google',
  },
  {
    key: 'deepseek',
    title: 'DeepSeek',
    description: 'DeepSeek models and the DeepSeek Harness runtime',
    keySlug: 'deepseek',
  },
  {
    key: 'jira',
    title: 'Jira Cloud',
    description: 'Search tickets, inspect issues, and update workflow status',
    keySlug: 'jira',
    signInSlug: 'jira',
    signInLabel: 'Sign in with Atlassian',
    keyLabel: 'Use an API token',
  },
  {
    key: 'github',
    title: 'GitHub',
    description: 'Clone, push, open pull requests, MCP server',
    keySlug: 'github',
    signInSlug: 'github',
    signInLabel: 'Sign in with GitHub',
    keyLabel: 'Use a personal access token',
  },
  {
    key: 'gitlab',
    title: 'GitLab',
    description: 'Clone, push, open merge requests, MCP server',
    keySlug: 'gitlab',
    signInSlug: 'gitlab',
    signInLabel: 'Sign in with GitLab',
    keyLabel: 'Use a personal access token',
  },
];

/** Provider panes for one integration category, shared by setup and Settings. */
export function providerGroupsForType(
  entries: CatalogEntry[],
  integrationType: string,
): ProviderGroup[] {
  const forStep = entries.filter((entry) => entry.integrationType === integrationType);
  const used = new Set<string>();
  const groups: ProviderGroup[] = [];
  for (const spec of GROUP_SPECS) {
    const keyCandidate = spec.keySlug ? forStep.find((e) => e.slug === spec.keySlug) : undefined;
    const signInCandidate = spec.signInSlug
      ? forStep.find((e) => e.slug === spec.signInSlug)
      : undefined;
    const keyEntry =
      keyCandidate && isConnectableFromWizard(keyCandidate) ? keyCandidate : undefined;
    const signInEntry =
      signInCandidate && signInOffered(signInCandidate) ? signInCandidate : undefined;
    if (!keyEntry && !signInEntry) continue;
    if (keyEntry) used.add(keyEntry.slug);
    if (signInEntry) used.add(signInEntry.slug);
    groups.push({
      key: spec.key,
      title: spec.title,
      description: spec.description,
      keyEntry,
      signInEntry,
      unavailable: spec.unavailable ?? [],
      signInLabel: spec.signInLabel ?? 'Sign in',
      keyLabel: spec.keyLabel ?? defaultKeyLabel(integrationType),
      keyHelpUrl: spec.keyHelpUrl ?? (keyEntry ? KEY_HELP_URLS[keyEntry.slug] : undefined),
    });
  }
  for (const entry of forStep) {
    if (used.has(entry.slug)) continue;
    groups.push({
      key: entry.slug,
      title: entry.name,
      description: entry.description,
      keyEntry: isConnectableFromWizard(entry) ? entry : undefined,
      signInEntry: signInOffered(entry) ? entry : undefined,
      unavailable: [],
      signInLabel: `Sign in with ${entry.name}`,
      keyLabel: defaultKeyLabel(integrationType),
      keyHelpUrl: KEY_HELP_URLS[entry.slug],
    });
  }
  return groups;
}

/** Panes for a setup step: known pairings first, then other catalog entries. */
export function providerGroups(entries: CatalogEntry[], step: WizardStep): ProviderGroup[] {
  if (!step.integrationType) return [];
  return providerGroupsForType(entries, step.integrationType);
}

/** True when this catalog entry has a usable connection. */
export function entryConnected(
  entry: CatalogEntry | undefined,
  connections: IntegrationConnection[] | undefined,
): boolean {
  if (!entry || !connections) return false;
  const connection = connectionForSlug(connections, entry.slug);
  return connection !== undefined && !connectionNeedsSignIn(connection);
}

/** The catalog entry a connect mode targets. */
export function entryForMode(group: ProviderGroup, mode: ConnectMode): CatalogEntry | undefined {
  return mode === 'signin' ? group.signInEntry : group.keyEntry;
}

/**
 * Ways this provider can be connected, sign-in first. Every mode stays open
 * however many accounts exist: a second GitHub account or a second key is
 * simply another connection with its own name.
 */
export function availableModes(group: ProviderGroup): ConnectMode[] {
  const modes: ConnectMode[] = [];
  if (group.signInEntry) modes.push('signin');
  if (group.keyEntry) modes.push('key');
  return modes;
}

/** The connection that makes a pane "connected", if any. */
export function groupConnection(
  group: ProviderGroup,
  connections: IntegrationConnection[] | undefined,
): IntegrationConnection | undefined {
  if (!connections) return undefined;
  for (const entry of [group.signInEntry, group.keyEntry]) {
    if (!entry) continue;
    const connection = connectionForSlug(connections, entry.slug);
    if (connection && !connectionNeedsSignIn(connection)) return connection;
  }
  return undefined;
}

export type AccessMode = 'local' | 'lan' | 'unknown';

/** Who can reach the web app, derived from the bind address `niuu up` used. */
export function accessMode(facts: HostFacts | null): AccessMode {
  const bind = (facts?.bind_host ?? '').trim();
  if (!bind) return 'unknown';
  if (bind === '127.0.0.1' || bind === 'localhost' || bind === '::1') return 'local';
  return 'lan';
}

/** Addresses the web app answers on, given the bind address and detected LAN host. */
export function accessUrls(facts: HostFacts | null): string[] {
  if (!facts || !facts.port) return [];
  const urls = [`http://127.0.0.1:${facts.port}`];
  if (accessMode(facts) === 'lan' && facts.external_host) {
    urls.push(`http://${facts.external_host}:${facts.port}`);
  }
  return urls;
}

export interface SystemCheck {
  name: string;
  passed: boolean;
  warnOnly: boolean;
  message: string;
}

/** A preflight result recorded by `niuu up` (snake_case, as written to host-facts.json). */
export interface HostCheck {
  name: string;
  passed: boolean;
  warn_only: boolean;
  message: string;
}

export function hostChecks(facts: HostFacts | null): SystemCheck[] {
  return (facts?.checks ?? []).map((check) => ({
    name: check.name,
    passed: check.passed,
    warnOnly: check.warn_only,
    message: check.message,
  }));
}

export interface SystemReport {
  host: HostFacts | null;
  checks: SystemCheck[];
  healthy: boolean;
}

export interface CatalogFieldSchema {
  label: string;
  type: string;
  default?: string;
  description?: string;
}

export interface CatalogSchema {
  required?: string[];
  properties?: Record<string, CatalogFieldSchema>;
}

export interface CredentialEnrollmentSpec {
  method: string;
  credentialField: string;
  defaultCredentialName: string;
}

export interface CatalogEntry {
  slug: string;
  name: string;
  description: string;
  integrationType: string;
  authType: string;
  credentialSchema: CatalogSchema;
  configSchema: CatalogSchema;
  /** How this entry signs in interactively, when it can at all. */
  credentialEnrollment?: CredentialEnrollmentSpec | null;
  /** Whether that sign-in can actually run on this install (client id configured, CLI present). */
  signInAvailable?: boolean;
  /** The sign-in runs through an OAuth application the install owns, and none is registered yet. */
  signInNeedsApp?: boolean;
  /** Whether the provider rejects OAuth applications without a client secret. */
  oauthClientSecretRequired?: boolean;
  /** OAuth scopes requested during interactive sign-in. */
  oauthScopes?: string[];
}

/** The OAuth application a person registers for GitHub or GitLab sign-in. */
export interface OAuthClientInput {
  /** Which of the provider's applications this is; empty means "default". */
  app?: string;
  clientId: string;
  clientSecret?: string;
  baseUrl?: string;
}

/** An OAuth application the install signs in through (never the secret). */
export interface OAuthApp {
  slug: string;
  app: string;
  clientId: string;
  hasSecret: boolean;
  baseUrl?: string;
  source: 'configured' | 'registered';
}

export const DEFAULT_OAUTH_APP = 'default';

/** The key an application is stored under, the way the platform derives it. */
export function oauthAppKey(name: string): string {
  const key = name
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
  return key || DEFAULT_OAUTH_APP;
}

export interface OAuthAppHelp {
  createUrl: string;
  createLabel: string;
  createHint: string;
  steps: string[];
  idLabel: string;
  secretLabel: string;
  /** Empty when the provider's device flow never needs a secret. */
  secretHint: string;
  /** Whether the app registration form should offer a self-hosted provider origin. */
  supportsCustomHost?: boolean;
  /** Whether the provider application must register Niuu's callback URL. */
  usesCallback?: boolean;
}

const OAUTH_APP_HELP: Record<string, OAuthAppHelp> = {
  github: {
    createUrl: 'https://github.com/settings/applications/new',
    createLabel: 'Create an OAuth App on GitHub',
    createHint:
      'Any name and URLs will do; the callback URL is not used. For an organisation that restricts third-party apps, create it under that organisation or approve it there.',
    steps: ['Tick "Enable Device Flow" and save.'],
    idLabel: 'Client ID',
    secretLabel: 'Client secret',
    secretHint: 'Optional. Only needed when the app issues expiring tokens; leave empty otherwise.',
    supportsCustomHost: true,
  },
  gitlab: {
    createUrl: 'https://gitlab.com/-/user_settings/applications',
    createLabel: 'Add an application on GitLab',
    createHint: 'Any name and redirect URI will do; the redirect URI is not used.',
    steps: ['Give it the "api" and "read_user" scopes and save.'],
    idLabel: 'Application ID',
    secretLabel: 'Secret',
    secretHint: '',
    supportsCustomHost: true,
  },
  jira: {
    createUrl: 'https://developer.atlassian.com/console/myapps/',
    createLabel: 'Create an OAuth 2.0 integration in Atlassian',
    createHint:
      'Add Jira API permissions for the scopes shown by Niuu, then configure the callback URL below.',
    steps: ['Copy the Client ID and Secret from the application settings.'],
    idLabel: 'Client ID',
    secretLabel: 'Client secret',
    secretHint: 'Required by Atlassian for authorization-code and refresh-token exchanges.',
    usesCallback: true,
  },
};

const GENERIC_APP_HELP: OAuthAppHelp = {
  createUrl: '',
  createLabel: 'Create an application with the provider',
  createHint: 'Enable its device flow.',
  steps: [],
  idLabel: 'Client ID',
  secretLabel: 'Client secret',
  secretHint: '',
};

/** Where and how to create the application a provider's sign-in runs through. */
export function oauthAppHelp(slug: string): OAuthAppHelp {
  return OAUTH_APP_HELP[slug] ?? GENERIC_APP_HELP;
}

/** True when the sign-in first needs the person's own OAuth application registered. */
export function signInNeedsApp(entry: CatalogEntry | undefined): boolean {
  return entry?.signInNeedsApp === true && entry.signInAvailable !== true;
}

export interface IntegrationConnection {
  id: string;
  slug: string;
  integrationType: string;
  credentialName: string;
  enabled: boolean;
  config: Record<string, unknown>;
  credentialStatus: string;
  /** When the stored token stops working (ISO 8601), if the provider told us. */
  credentialExpiresAt?: string | null;
  /** Why the credential is unusable, e.g. `refresh_failed`, if it is. */
  credentialErrorCode?: string | null;
}

export interface IntegrationTestResult {
  success: boolean;
  provider: string;
  workspace: string | null;
  user: string | null;
  error: string | null;
  /** What the check proved, e.g. "42 repositories reachable" or "Key works · 31 models". */
  detail: string | null;
  /** Repositories the credential can see (first page), for source control. */
  repositories: string[];
}

export interface ConnectIntegrationInput {
  connectionId?: string;
  slug: string;
  credentialName: string;
  credential: Record<string, string>;
  config: Record<string, unknown>;
}

/** Lifecycle of one interactive provider sign-in (Claude subscription, Codex device code). */
export type EnrollmentState =
  'pending' | 'awaiting_user' | 'complete' | 'failed' | 'expired' | 'cancelled';

export interface Enrollment {
  id: string;
  connectionId: string;
  providerSlug: string;
  credentialName: string;
  state: EnrollmentState;
  /** Where the user signs in; empty until the CLI has produced it. */
  verificationUri: string;
  /** Device code to enter on the provider's page (device-code logins only). */
  userCode: string;
  expiresAt: string;
  errorCode: string;
  /** True when the provider hands the user a code to paste back (Claude). */
  inputRequired: boolean;
}

export function isEnrollmentActive(enrollment: Enrollment | undefined): boolean {
  return enrollment?.state === 'pending' || enrollment?.state === 'awaiting_user';
}

/** Human explanation for a failed, expired or cancelled sign-in. */
export function enrollmentFailureMessage(enrollment: Enrollment): string {
  if (enrollment.state === 'expired') return 'The sign-in timed out. Start it again.';
  if (enrollment.state === 'cancelled') return 'Sign-in cancelled.';
  const code = enrollment.errorCode;
  if (code === 'runner_start_failed' || code === 'login_worker_missing') {
    return 'The sign-in helper could not be started on this host. Check the platform logs.';
  }
  if (code === 'provider_login_rejected') return 'The provider rejected the sign-in.';
  if (code === 'login_worker_failed') {
    return 'The sign-in helper exited before finishing. The platform log (docker compose logs niuu) has its exit code and output.';
  }
  if (code === 'claude_token_not_found') {
    return 'Claude finished without handing back a token. Try again.';
  }
  if (code === 'agy_token_not_found') {
    return 'Antigravity finished without handing back a token. Sign in again and paste the code or the full URL Google shows you.';
  }
  if (code?.startsWith('agy_exit_')) {
    return `The Antigravity sign-in helper exited with code ${code.slice('agy_exit_'.length)} before finishing. Try again.`;
  }
  if (code?.startsWith('grok_exit_')) {
    return `The Grok sign-in helper exited with code ${code.slice('grok_exit_'.length)} before finishing. Try again.`;
  }
  if (code === 'unexpected_login_url') {
    return 'The sign-in helper was sent to an unexpected address and stopped for safety.';
  }
  return code ? `Sign-in failed (${code}).` : 'Sign-in failed.';
}

/** Wizard screens in presentation order. Only screens with a live backend appear. */
export type WizardStepId =
  'welcome' | 'system' | 'model' | 'providers' | 'git' | 'tracker' | 'mcp' | 'runtime' | 'finish';

export interface WizardStep {
  id: WizardStepId;
  label: string;
  /** Integration category this step connects, when it is an integrations step. */
  integrationType?: 'ai_provider' | 'source_control' | 'issue_tracker';
}

export const WIZARD_STEPS: readonly WizardStep[] = [
  { id: 'welcome', label: 'Welcome' },
  { id: 'system', label: 'System check' },
  { id: 'model', label: 'Local model' },
  { id: 'providers', label: 'AI providers', integrationType: 'ai_provider' },
  { id: 'git', label: 'Git', integrationType: 'source_control' },
  { id: 'tracker', label: 'Tickets', integrationType: 'issue_tracker' },
  { id: 'mcp', label: 'MCP servers' },
  { id: 'runtime', label: 'Runtime & access' },
  { id: 'finish', label: 'Finish' },
];

/** Backend step id recorded for a wizard screen (the backend uses `launch` for finish). */
export function backendStepId(step: WizardStepId): string {
  return step === 'finish' ? 'launch' : step;
}

export function stepIndex(step: WizardStepId): number {
  return WIZARD_STEPS.findIndex((candidate) => candidate.id === step);
}

export function nextStep(step: WizardStepId): WizardStepId | null {
  const next = WIZARD_STEPS[stepIndex(step) + 1];
  return next ? next.id : null;
}

export function previousStep(step: WizardStepId): WizardStepId | null {
  const index = stepIndex(step);
  const previous = index > 0 ? WIZARD_STEPS[index - 1] : undefined;
  return previous ? previous.id : null;
}

export function isStepDone(state: SetupState | undefined, step: WizardStepId): boolean {
  if (!state) return false;
  const id = backendStepId(step);
  return state.completedSteps.some((record) => record.step === id);
}

/** Entries that take a pasted key or token: they have credential fields to fill in. */
export function isConnectableFromWizard(entry: CatalogEntry): boolean {
  return Object.keys(entry.credentialSchema.properties ?? {}).length > 0;
}

/** Entries that can sign in through the provider (browser, device code or CLI). */
export function supportsSignIn(entry: CatalogEntry): boolean {
  return entry.credentialEnrollment != null;
}

/** Sign-in entries with no key form: the only way in is the provider's flow. */
export function needsInteractiveSignIn(entry: CatalogEntry): boolean {
  return supportsSignIn(entry) && !isConnectableFromWizard(entry);
}

/** Why a sign-in cannot run here, in the user's words. */
/**
 * Whether the wizard offers signing in through this entry. A sign-in the
 * install cannot run (no shipped client id, no helper image) is simply not
 * offered: the person at the keyboard is never asked to configure anything.
 */
export function signInOffered(entry: CatalogEntry): boolean {
  return supportsSignIn(entry) && (entry.signInAvailable !== false || signInNeedsApp(entry));
}

export function catalogForStep(entries: CatalogEntry[], step: WizardStep): CatalogEntry[] {
  if (!step.integrationType) return [];
  return entries.filter((entry) => entry.integrationType === step.integrationType);
}

/** Credential states in which a connection exists but cannot be used yet. */
const UNUSABLE_CREDENTIAL_STATUSES = new Set(['auth_required', 'enrolling']);

/** True when the connection's credential still has to be (re)established. */
export function connectionNeedsSignIn(connection: IntegrationConnection): boolean {
  return UNUSABLE_CREDENTIAL_STATUSES.has(connection.credentialStatus);
}

const MINUTE_MS = 60_000;
const HOUR_MS = 60 * MINUTE_MS;
const DAY_MS = 24 * HOUR_MS;

function shortDuration(ms: number): string {
  if (ms >= 2 * DAY_MS) return `${Math.round(ms / DAY_MS)} days`;
  if (ms >= HOUR_MS) {
    const hours = Math.floor(ms / HOUR_MS);
    const minutes = Math.round((ms - hours * HOUR_MS) / MINUTE_MS);
    return minutes > 0 ? `${hours} h ${minutes} min` : `${hours} h`;
  }
  return `${Math.max(1, Math.round(ms / MINUTE_MS))} min`;
}

/**
 * How long the stored token is still good for, or that it has run out.
 * Null when the provider gave no expiry (API keys, most sign-ins).
 */
export function credentialExpiryLabel(
  connection: IntegrationConnection,
  now: number = Date.now(),
): string | null {
  if (!connection.credentialExpiresAt) return null;
  const expires = Date.parse(connection.credentialExpiresAt);
  if (Number.isNaN(expires)) return null;
  const left = expires - now;
  if (left <= 0) return 'Token expired';
  return `Token valid for ${shortDuration(left)}`;
}

/** Plain words for why a connection cannot be used, when the platform recorded a reason. */
export function credentialProblemLabel(connection: IntegrationConnection): string | null {
  const code = connection.credentialErrorCode;
  if (!code) return null;
  if (code === 'refresh_failed') {
    return 'The token could not be renewed automatically. Sign in again.';
  }
  if (code === 'oauth_reconnect_required') {
    return 'The provider no longer accepts the stored sign-in. Sign in again.';
  }
  if (
    code === 'login_worker_failed' ||
    code === 'runner_start_failed' ||
    code === 'enrollment_failed'
  ) {
    return 'The last sign-in did not finish. Start it again.';
  }
  if (code === 'enrollment_expired') return 'The last sign-in timed out. Start it again.';
  if (code === 'provider_login_rejected') return 'The provider rejected the last sign-in.';
  return `Last sign-in problem: ${code.replace(/_/g, ' ')}.`;
}

export function connectionForSlug(
  connections: IntegrationConnection[],
  slug: string,
): IntegrationConnection | undefined {
  return connections.find((connection) => connection.slug === slug && connection.enabled);
}

const GIB = 1024 ** 3;

export function formatGib(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 GiB';
  return `${Math.round(bytes / GIB)} GiB`;
}

export function formatGpu(gpu: GpuFacts, systemMemoryBytes = 0): string {
  if (gpu.shares_system_memory) {
    return systemMemoryBytes > 0
      ? `${gpu.name} · ${formatGib(systemMemoryBytes)} shared with the system`
      : `${gpu.name} · shares system memory`;
  }
  const gib = Math.round(gpu.memory_total_mib / 1024);
  return gib > 0 ? `${gpu.name} · ${gib} GiB` : gpu.name;
}

/** Presentation only: the reference target gets its name on the welcome screen. */
export function hostFlavor(facts: HostFacts | null): string {
  if (!facts) return 'this machine';
  const gpuNames = facts.gpus.map((gpu) => gpu.name.toLowerCase()).join(' ');
  if (gpuNames.includes('gb10') || gpuNames.includes('dgx')) return 'this DGX Spark';
  if (facts.gpus.length > 0) return 'this GPU host';
  return 'this machine';
}

export interface HostChip {
  label: string;
  tone: 'brand' | 'neutral' | 'ok';
}

export function hostChips(facts: HostFacts | null): HostChip[] {
  if (!facts) return [];
  const chips: HostChip[] = [{ label: facts.hostname, tone: 'brand' }];
  chips.push({ label: `${facts.os_name} ${facts.os_version} · ${facts.arch}`, tone: 'neutral' });
  if (facts.memory_total_bytes > 0) {
    chips.push({ label: `${formatGib(facts.memory_total_bytes)} memory`, tone: 'neutral' });
  }
  for (const gpu of facts.gpus) {
    chips.push({ label: formatGpu(gpu, facts.memory_total_bytes), tone: 'ok' });
  }
  if (facts.docker_version) {
    chips.push({ label: `Docker ${facts.docker_version}`, tone: 'neutral' });
  }
  return chips;
}

/** Default credential name for a connection made by the wizard. */
export function credentialNameFor(slug: string): string {
  return `${slug}-setup`.toLowerCase().replace(/[^a-z0-9_-]/g, '-');
}

function slugifyAccount(name: string): string {
  return name
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
}

/**
 * The credential a new account stores under: the method's default name for
 * the first account, `<slug>-<name>` once the person names it. Names are
 * what tells two GitHub or two Anthropic accounts apart.
 */
export function accountCredentialName(
  entry: CatalogEntry,
  mode: ConnectMode,
  accountName: string,
): string {
  const suffix = slugifyAccount(accountName);
  if (suffix) return `${entry.slug}-${suffix}`;
  if (mode === 'signin') {
    return entry.credentialEnrollment?.defaultCredentialName ?? credentialNameFor(entry.slug);
  }
  return credentialNameFor(entry.slug);
}

/** Every usable or pending connection a provider group has, one per account. */
export function groupConnections(
  group: ProviderGroup,
  connections: IntegrationConnection[] | undefined,
): IntegrationConnection[] {
  if (!connections) return [];
  const slugs = new Set(
    [group.signInEntry?.slug, group.keyEntry?.slug].filter((slug): slug is string => !!slug),
  );
  return connections.filter((connection) => connection.enabled && slugs.has(connection.slug));
}

/** How a row names an account: the part after the provider slug, or "default". */
export function connectionLabel(connection: IntegrationConnection, group: ProviderGroup): string {
  const slugs = [group.signInEntry?.slug, group.keyEntry?.slug].filter(
    (slug): slug is string => !!slug,
  );
  let rest = connection.credentialName;
  for (const slug of slugs) {
    if (rest.startsWith(`${slug}-`)) {
      rest = rest.slice(slug.length + 1);
      break;
    }
  }
  if (!rest || rest === 'setup' || rest === 'signin' || rest === 'credentials') return 'default';
  return rest.replace(/-/g, ' ');
}

export function requiredCredentialKeys(entry: CatalogEntry): string[] {
  const required = entry.credentialSchema.required ?? [];
  if (required.length > 0) return required;
  return Object.keys(entry.credentialSchema.properties ?? {});
}

export function missingCredentialKeys(
  entry: CatalogEntry,
  values: Record<string, string>,
): string[] {
  return requiredCredentialKeys(entry).filter((key) => !(values[key] ?? '').trim());
}

export function requiredConfigKeys(entry: CatalogEntry): string[] {
  return entry.configSchema.required ?? [];
}

export function missingConfigKeys(entry: CatalogEntry, values: Record<string, string>): string[] {
  return requiredConfigKeys(entry).filter((key) => {
    const schema = entry.configSchema.properties?.[key];
    return !((values[key] ?? '').trim() || schema?.default?.trim());
  });
}

/** Config values to send: typed inputs, with schema defaults filled in when blank. */
export function buildConfigPayload(
  entry: CatalogEntry,
  values: Record<string, string>,
): Record<string, unknown> {
  const payload: Record<string, unknown> = {};
  for (const [key, schema] of Object.entries(entry.configSchema.properties ?? {})) {
    const raw = (values[key] ?? '').trim() || schema.default?.trim() || '';
    if (!raw) continue;
    if (schema.type === 'string[]') {
      payload[key] = raw
        .split(',')
        .map((item) => item.trim())
        .filter(Boolean);
      continue;
    }
    payload[key] = raw;
  }
  return payload;
}

/**
 * What to show for a failed request: the platform's own words (the `detail`
 * an API error carries) rather than the generic status line.
 */
export function errorMessage(error: unknown): string {
  if (error && typeof error === 'object') {
    const detail = (error as { detail?: unknown }).detail;
    if (typeof detail === 'string' && detail.trim()) return detail;
    const message = (error as { message?: unknown }).message;
    if (typeof message === 'string' && message.trim()) return message;
  }
  return String(error);
}
