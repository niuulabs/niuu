/**
 * Mock adapters for Völundr ports — used in tests and dev mode.
 */
import type { SecretRequest } from '@niuulabs/domain';
import type { IVolundrService } from '../ports/IVolundrService';
import { roomRoleOfProjectRole } from '../models/volundr.model';
import type {
  ForgeProject,
  ProjectMember,
  SessionParticipant,
  TeamCatalogEntry,
  TeamIntegration,
  ProjectMemoryMount,
  TeamIntegrationUse,
  TeamRoute,
} from '../models/volundr.model';
import type { IClusterAdapter } from '../ports/IClusterAdapter';
import type { ISessionStore } from '../ports/ISessionStore';
import type { IPtyStream } from '../ports/IPtyStream';
import type { IMetricsStream } from '../ports/IMetricsStream';
import type { IFileSystemPort, FileTreeNode } from '../ports/IFileSystemPort';
import type {
  CatalogEntry,
  VolundrSession,
  VolundrStats,
  SessionMessageDelivery,
  StoredCredential,
  FeatureModule,
  SecretType,
  SessionDefinition,
  IntegrationConnection,
  ClusterResourceInfo,
  McpServerConfig,
  VolundrLaunchSpec,
  VolundrRepo,
  TrackerIssue,
  VolundrWorkspace,
  ExternalSession,
  SessionReadState,
} from '../models/volundr.model';
import type { Cluster } from '../domain/cluster';
import { SessionReadStateConflictError, type Session } from '../domain/session';
import { createMockComputeHosts } from './computeHosts.mock';

// ---------------------------------------------------------------------------
// Seed data
// ---------------------------------------------------------------------------

const SEED_SESSIONS: VolundrSession[] = [
  {
    id: 'sess-1',
    name: 'feat/refactor-auth',
    source: { type: 'git', repo: 'github.com/niuulabs/volundr', branch: 'feat/refactor-auth' },
    status: 'running',
    model: 'claude-sonnet',
    lastActive: Date.now() - 60_000,
    messageCount: 14,
    tokensUsed: 8_400,
    taskType: 'skuld-claude',
    activityState: 'active',
  },
  {
    id: 'sess-2',
    name: 'fix/login-redirect',
    source: { type: 'git', repo: 'github.com/niuulabs/volundr', branch: 'fix/login-redirect' },
    status: 'stopped',
    model: 'claude-haiku',
    lastActive: Date.now() - 3_600_000,
    messageCount: 6,
    tokensUsed: 1_200,
    taskType: 'skuld-claude',
    activityState: null,
  },
];

const SEED_SECRET_REQUESTS: SecretRequest[] = [
  {
    id: 'secret-request-1',
    sessionId: 'sess-1',
    name: 'GITLAB_TOKEN',
    purpose: 'Push the release branch to the internal GitLab',
    target: 'gitlab.niuu.world',
    status: 'pending',
    keep: null,
    credentialName: null,
  },
];

const SEED_STATS: VolundrStats = {
  activeSessions: 8,
  totalSessions: 12,
  sessionsToday: 4,
  tokensToday: 1_080_000,
  localTokens: 0,
  cloudTokens: 1_080_000,
  costToday: 33.72,
  sparklines: {
    activePods: [3, 4, 3, 5, 6, 5, 7, 8, 7, 6, 5, 6, 7, 8, 7, 7, 6, 7, 8, 7, 6, 7, 7, 8],
    tokensToday: [
      20_000, 30_000, 25_000, 40_000, 35_000, 45_000, 60_000, 55_000, 50_000, 40_000, 45_000,
      55_000, 60_000, 65_000, 55_000, 50_000, 45_000, 60_000, 70_000, 65_000, 55_000, 60_000,
      65_000, 75_000,
    ],
    costToday: [1, 2, 2, 3, 3, 4, 5, 5, 5, 4, 4, 5, 6, 7, 6, 6, 5, 6, 7, 7, 6, 7, 7, 8],
    sessionsToday: [
      0, 1, 0, 2, 1, 1, 3, 2, 0, 1, 2, 4, 3, 2, 1, 0, 2, 3, 4, 2, 1, 3, 5, 4, 2, 3, 4, 6, 3, 4,
    ],
  },
};

const SEED_CREDENTIALS: StoredCredential[] = [
  {
    id: 'cred-1',
    name: 'anthropic-key',
    secretType: 'api_key',
    keys: ['ANTHROPIC_API_KEY'],
    scope: 'global',
    used: 42,
    metadata: {},
    createdAt: '2026-01-03T12:00:00Z',
    updatedAt: '2d ago',
  },
  {
    id: 'cred-2',
    name: 'openai-key',
    secretType: 'api_key',
    keys: ['OPENAI_API_KEY'],
    scope: 'global',
    used: 17,
    metadata: {},
    createdAt: '2026-01-03T12:00:00Z',
    updatedAt: '2d ago',
  },
  {
    id: 'cred-3',
    name: 'google-key',
    secretType: 'api_key',
    keys: ['GOOGLE_API_KEY'],
    scope: 'global',
    used: 3,
    metadata: {},
    createdAt: '2026-01-03T12:00:00Z',
    updatedAt: '2d ago',
  },
  {
    id: 'cred-4',
    name: 'aws-mimir',
    secretType: 'api_key',
    keys: ['AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY'],
    scope: 'launch-spec:standard-codex',
    used: 6,
    metadata: {},
    createdAt: '2026-01-02T12:00:00Z',
    updatedAt: '3d ago',
  },
  {
    id: 'cred-5',
    name: 'hf-hub',
    secretType: 'api_key',
    keys: ['HF_TOKEN'],
    scope: 'global',
    used: 4,
    metadata: {},
    createdAt: '2026-01-01T12:00:00Z',
    updatedAt: '2w ago',
  },
  {
    id: 'cred-6',
    name: 'github-niuu',
    secretType: 'git_credential',
    keys: ['GIT_USERNAME', 'GIT_PASSWORD'],
    scope: 'global',
    used: 128,
    metadata: {},
    createdAt: '2025-12-18T12:00:00Z',
    updatedAt: '1w ago',
  },
  {
    id: 'cred-7',
    name: 'linear-oauth',
    secretType: 'oauth_token',
    keys: ['LINEAR_TOKEN', 'LINEAR_REFRESH'],
    scope: 'global',
    used: 14,
    metadata: {},
    createdAt: '2025-12-27T12:00:00Z',
    updatedAt: '6h ago',
  },
  {
    id: 'cred-8',
    name: 'ssh-deploy',
    secretType: 'ssh_key',
    keys: ['id_ed25519', 'id_ed25519.pub'],
    scope: 'launch-spec:standard-claude',
    used: 2,
    metadata: {},
    createdAt: '2025-11-15T12:00:00Z',
    updatedAt: '1mo ago',
  },
  {
    id: 'cred-9',
    name: 'tls-niuu-internal',
    secretType: 'tls_cert',
    keys: ['tls.crt', 'tls.key', 'ca.crt'],
    scope: 'cluster:valaskjalf',
    used: 0,
    metadata: {},
    createdAt: '2025-10-18T12:00:00Z',
    updatedAt: '3mo ago',
  },
];

const SEED_REPOS: VolundrRepo[] = [
  {
    provider: 'github',
    org: 'niuulabs',
    name: 'volundr',
    cloneUrl: 'github.com/niuulabs/volundr',
    url: 'https://github.com/niuulabs/volundr',
    defaultBranch: 'main',
    branches: ['main', 'develop', 'feat/host-profiles'],
    account: 'github-primary',
  },
  {
    provider: 'github',
    org: 'niuulabs',
    name: 'bifrost',
    cloneUrl: 'github.com/niuulabs/bifrost',
    url: 'https://github.com/niuulabs/bifrost',
    defaultBranch: 'main',
    branches: ['main', 'feat/provider-router'],
  },
];

const SEED_WORKSPACES: VolundrWorkspace[] = [
  {
    id: 'ws-1',
    pvcName: 'pvc-volundr-main',
    sessionId: 'sess-arch-1',
    ownerId: 'dev-user',
    tenantId: 't1',
    sizeGb: 14,
    status: 'archived',
    createdAt: '2026-04-01T12:00:00Z',
    archivedAt: '2026-04-20T12:00:00Z',
    sessionName: 'main',
    sourceUrl: 'github.com/niuulabs/volundr',
    sourceRef: 'main',
  },
  {
    id: 'ws-2',
    pvcName: 'pvc-bifrost-provider-router',
    sessionId: 'sess-arch-2',
    ownerId: 'dev-user',
    tenantId: 't1',
    sizeGb: 8,
    status: 'archived',
    createdAt: '2026-04-02T12:00:00Z',
    archivedAt: '2026-04-18T12:00:00Z',
    sessionName: 'provider-router',
    sourceUrl: 'github.com/niuulabs/bifrost',
    sourceRef: 'feat/provider-router',
  },
];

const SEED_INTEGRATIONS: IntegrationConnection[] = [
  {
    id: 'github-primary',
    slug: 'github',
    integrationType: 'source_control',
    credentialName: 'github-primary',
    enabled: true,
    credentialStatus: 'active',
    createdAt: '2026-04-01T12:00:00Z',
    updatedAt: '2026-04-24T12:00:00Z',
  },
  {
    id: 'linear-main',
    slug: 'linear',
    integrationType: 'issue_tracker',
    credentialName: 'linear-main',
    enabled: true,
    credentialStatus: 'active',
    createdAt: '2026-04-02T12:00:00Z',
    updatedAt: '2026-04-23T12:00:00Z',
  },
  {
    id: 'claude-code-setup',
    slug: 'claude-code',
    integrationType: 'ai_provider',
    credentialName: 'claude-code-setup',
    enabled: true,
    credentialStatus: 'active',
    createdAt: '2026-04-03T12:00:00Z',
    updatedAt: '2026-04-23T12:00:00Z',
  },
  {
    id: 'codex-setup',
    slug: 'codex',
    integrationType: 'ai_provider',
    credentialName: 'codex-setup',
    enabled: true,
    credentialStatus: 'active',
    createdAt: '2026-04-03T12:00:00Z',
    updatedAt: '2026-04-23T12:00:00Z',
  },
];

/** The built-in catalog's AI providers and Git hosts, as the platform serves them. */
export const SEED_INTEGRATION_CATALOG: CatalogEntry[] = [
  {
    id: 'anthropic',
    slug: 'anthropic',
    name: 'Anthropic (Claude API)',
    description: 'Anthropic API key for Claude models',
    integrationType: 'ai_provider',
    modelVendor: 'anthropic',
  },
  {
    id: 'claude-code',
    slug: 'claude-code',
    name: 'Claude Code (subscription)',
    description: 'Connect your Claude subscription for Claude Code sessions',
    integrationType: 'ai_provider',
    modelVendor: 'anthropic',
  },
  {
    id: 'openai',
    slug: 'openai',
    name: 'OpenAI',
    description: 'OpenAI API key for GPT/Codex models',
    integrationType: 'ai_provider',
    modelVendor: 'openai',
  },
  {
    id: 'codex',
    slug: 'codex',
    name: 'OpenAI Codex (ChatGPT)',
    description: 'ChatGPT subscription login for Codex runtimes',
    integrationType: 'ai_provider',
    modelVendor: 'openai',
  },
  {
    id: 'xai',
    slug: 'xai',
    name: 'xAI (Grok)',
    description: 'xAI API key for Grok models',
    integrationType: 'ai_provider',
    modelVendor: 'xai',
  },
  {
    id: 'deepseek',
    slug: 'deepseek',
    name: 'DeepSeek',
    description: 'DeepSeek API key for DeepSeek models and the DeepSeek Harness runtime',
    integrationType: 'ai_provider',
    modelVendor: 'deepseek',
  },
  {
    id: 'github',
    slug: 'github',
    name: 'GitHub',
    description: 'GitHub source control',
    integrationType: 'source_control',
    modelVendor: '',
  },
  {
    id: 'linear',
    slug: 'linear',
    name: 'Linear',
    description: 'Linear issue tracker',
    integrationType: 'issue_tracker',
    modelVendor: '',
  },
];

const SEED_TRACKER_ISSUES: TrackerIssue[] = [
  {
    id: 'issue-1',
    identifier: 'NIU-801',
    title: 'Polish forge launch defaults',
    status: 'in_progress',
    url: 'https://linear.app/niuu/issue/NIU-801',
  },
  {
    id: 'issue-2',
    identifier: 'NIU-802',
    title: 'Hook tracker issue launch context into sessions',
    status: 'todo',
    url: 'https://linear.app/niuu/issue/NIU-802',
  },
];

const SEED_CLUSTER_RESOURCES: ClusterResourceInfo = {
  resourceTypes: [
    { name: 'cpu', resourceKey: 'cpu', displayName: 'CPU', unit: 'cores', category: 'compute' },
    {
      name: 'memory',
      resourceKey: 'memory',
      displayName: 'Memory',
      unit: 'bytes',
      category: 'memory',
    },
    { name: 'gpu', resourceKey: 'gpu', displayName: 'GPU', unit: 'count', category: 'accelerator' },
  ],
  nodes: [
    {
      name: 'forge-a',
      labels: {},
      allocatable: { cpu: '16', memory: '32Gi', gpu: '1' },
      allocated: { cpu: '4', memory: '8Gi', gpu: '0' },
      available: { cpu: '12', memory: '24Gi', gpu: '1' },
    },
    {
      name: 'forge-b',
      labels: {},
      allocatable: { cpu: '24', memory: '48Gi', gpu: '2' },
      allocated: { cpu: '8', memory: '16Gi', gpu: '1' },
      available: { cpu: '16', memory: '32Gi', gpu: '1' },
    },
  ],
};

const SEED_MCP_SERVERS: McpServerConfig[] = [
  {
    name: 'filesystem',
    type: 'stdio',
    command: 'uvx',
    args: ['mcp-filesystem', '/workspace'],
  },
  {
    name: 'git',
    type: 'stdio',
    command: 'uvx',
    args: ['mcp-git'],
  },
];

const SEED_LAUNCH_SPECS: VolundrLaunchSpec[] = [
  {
    id: 'spec-fast-review',
    scope: 'user',
    name: 'fast-review',
    description: 'Quick review setup for the main repo',
    isDefault: true,
    sessionDefinition: null,
    createdAt: '2026-04-01T12:00:00Z',
    updatedAt: '2026-04-20T12:00:00Z',
    cliTool: 'claude',
    workloadType: 'skuld-claude',
    model: 'sonnet-primary',
    systemPrompt: 'Review changes and summarize the main risks.',
    resourceConfig: { cpu: '2', memory: '8Gi' },
    mcpServers: [SEED_MCP_SERVERS[0]!],
    terminalSidecar: { enabled: true, allowedCommands: [] },
    skills: [],
    rules: [],
    envVars: { LOG_LEVEL: 'info' },
    envSecretRefs: ['github-niuu'],
    source: { type: 'git', repo: 'github.com/niuulabs/volundr', branch: 'main' },
    integrationIds: ['github-primary'],
    repos: [],
    setupScripts: ['pnpm install'],
    workspaceLayout: {},
    workloadConfig: {},
  },
];

const SEED_CLUSTERS: Cluster[] = [
  // ── Original clusters (other tests depend on exact shape) ─────────────
  {
    id: 'cl-eitri',
    realm: 'asgard',
    name: 'Eitri',
    kind: 'primary',
    status: 'healthy',
    region: 'ca-hamilton-1',
    capacity: { cpu: 64, memMi: 131_072, gpu: 4 },
    used: { cpu: 12, memMi: 24_576, gpu: 2 },
    disk: { usedGi: 820, totalGi: 2048, systemGi: 120, podsGi: 580, logsGi: 120 },
    nodes: [
      { id: 'n-1', status: 'ready', role: 'worker' },
      { id: 'n-2', status: 'ready', role: 'worker' },
    ],
    pods: [
      {
        name: 'volundr-auth-refactor-7b2f',
        status: 'running',
        startedAt: new Date(Date.now() - 3_600_000).toISOString(),
        cpuUsed: 2.1,
        cpuLimit: 4,
        memUsedMi: 5_400,
        memLimitMi: 16_384,
        restarts: 0,
      },
    ],
    runningSessions: 1,
    queuedProvisions: 0,
  },
  {
    id: 'cl-brokkr',
    realm: 'midgard',
    name: 'Brokkr',
    kind: 'edge',
    status: 'warning',
    region: 'ca-toronto',
    capacity: { cpu: 32, memMi: 65_536, gpu: 0 },
    used: { cpu: 8, memMi: 16_384, gpu: 0 },
    disk: { usedGi: 310, totalGi: 1024, systemGi: 80, podsGi: 180, logsGi: 50 },
    nodes: [
      { id: 'n-3', status: 'ready', role: 'worker' },
      { id: 'n-4', status: 'notready', role: 'worker' },
      { id: 'n-5', status: 'cordoned', role: 'worker' },
    ],
    pods: [
      {
        name: 'mimir-bge-reindex-a1c3',
        status: 'running',
        startedAt: new Date(Date.now() - 2_400_000).toISOString(),
        cpuUsed: 3.6,
        cpuLimit: 4,
        memUsedMi: 22_100,
        memLimitMi: 32_768,
        restarts: 1,
      },
      {
        name: 'ravn-triggers-ui-e4d9',
        status: 'idle',
        startedAt: new Date(Date.now() - 28_800_000).toISOString(),
        cpuUsed: 0.2,
        cpuLimit: 2,
        memUsedMi: 1_100,
        memLimitMi: 4_096,
        restarts: 0,
      },
    ],
    runningSessions: 2,
    queuedProvisions: 1,
  },
  // ── Additional clusters for forge-overview visual density ─────────────
  {
    id: 'cl-valhalla',
    realm: 'asgard',
    name: 'Valhalla',
    kind: 'gpu',
    status: 'healthy',
    region: 'ca-hamilton-2',
    capacity: { cpu: 64, memMi: 131_072, gpu: 8 },
    used: { cpu: 8, memMi: 32_768, gpu: 6 },
    disk: { usedGi: 400, totalGi: 2048, systemGi: 100, podsGi: 250, logsGi: 50 },
    nodes: [{ id: 'n-6', status: 'ready', role: 'worker' }],
    pods: [],
    runningSessions: 1,
    queuedProvisions: 0,
  },
  {
    id: 'cl-noatun',
    realm: 'midgard',
    name: 'Nóatún',
    kind: 'local',
    status: 'healthy',
    region: 'eu-amsterdam',
    capacity: { cpu: 32, memMi: 65_536, gpu: 0 },
    used: { cpu: 4, memMi: 12_288, gpu: 0 },
    disk: { usedGi: 200, totalGi: 1024, systemGi: 60, podsGi: 110, logsGi: 30 },
    nodes: [{ id: 'n-7', status: 'ready', role: 'worker' }],
    pods: [],
    runningSessions: 0,
    queuedProvisions: 0,
  },
  {
    id: 'cl-glitnir',
    realm: 'midgard',
    name: 'Glitnir',
    kind: 'observ',
    status: 'healthy',
    region: 'us-east',
    capacity: { cpu: 32, memMi: 65_536, gpu: 0 },
    used: { cpu: 2, memMi: 8_192, gpu: 0 },
    disk: { usedGi: 180, totalGi: 1024, systemGi: 40, podsGi: 100, logsGi: 40 },
    nodes: [{ id: 'n-8', status: 'ready', role: 'worker' }],
    pods: [],
    runningSessions: 0,
    queuedProvisions: 0,
  },
  {
    id: 'cl-jarnvidr',
    realm: 'jotunheim',
    name: 'Járnviðr',
    kind: 'media',
    status: 'healthy',
    region: 'ap-tokyo',
    capacity: { cpu: 16, memMi: 32_768, gpu: 3 },
    used: { cpu: 1, memMi: 4_096, gpu: 1 },
    disk: { usedGi: 90, totalGi: 512, systemGi: 30, podsGi: 40, logsGi: 20 },
    nodes: [{ id: 'n-9', status: 'ready', role: 'worker' }],
    pods: [],
    runningSessions: 0,
    queuedProvisions: 0,
  },
];

const SEED_DOMAIN_SESSIONS: Session[] = [
  // ── Booting ──────────────────────────────────────────────
  {
    id: 'niuu-integration-tests',
    ravnId: 'r-integ',
    personaName: 's-4915',
    templateId: 'tpl-default',
    clusterId: 'Valaskjálf',
    state: 'provisioning',
    startedAt: new Date(Date.now() - 60_000).toISOString(),
    connectionType: 'cli',
    startup: {
      startedAt: new Date(Date.now() - 60_000).toISOString(),
      progressError: null,
      stages: [
        {
          key: 'launch',
          label: 'Preparing launch',
          state: 'done',
          detail: null,
          startedAt: new Date(Date.now() - 60_000).toISOString(),
          finishedAt: new Date(Date.now() - 58_000).toISOString(),
        },
        {
          key: 'volumes',
          label: 'Attaching volumes',
          state: 'active',
          detail: 'AttachVolume.Attach succeeded for volume "pvc-mock"',
          startedAt: new Date(Date.now() - 58_000).toISOString(),
          finishedAt: null,
        },
        {
          key: 'containers',
          label: 'Starting containers',
          state: 'pending',
          detail: null,
          startedAt: null,
          finishedAt: null,
        },
      ],
    },
    preview: 'cloning',
    resources: {
      cpuRequest: 2,
      cpuLimit: 4,
      cpuUsed: 0,
      memRequestMi: 1_024,
      memLimitMi: 2_048,
      memUsedMi: 0,
      gpuCount: 0,
    },
    env: {},
    events: [
      {
        ts: new Date(Date.now() - 60_000).toISOString(),
        kind: 'provisioning',
        body: 'cloning repo',
      },
    ],
  },
  // ── Running / idle ───────────────────────────────────────
  {
    id: 'laptop-volundr-local',
    ravnId: 'r-local',
    personaName: '~/code/niuu',
    templateId: 'tpl-default',
    clusterId: 'Eitri',
    state: 'running',
    startedAt: new Date(Date.now() - 14_400_000).toISOString(),
    readyAt: new Date(Date.now() - 14_390_000).toISOString(),
    lastActivityAt: new Date(Date.now() - 30_000).toISOString(),
    connectionType: 'cli',
    tokensIn: 10_000,
    tokensOut: 3_600,
    costCents: 44,
    preview: 'reading volundr/web/src/modules/volundr/pages/V…',
    resources: {
      cpuRequest: 2,
      cpuLimit: 4,
      cpuUsed: 1.2,
      memRequestMi: 2_048,
      memLimitMi: 4_096,
      memUsedMi: 1_800,
      gpuCount: 0,
    },
    env: {},
    events: [],
  },
  {
    id: 'mimir-bge-reindex',
    ravnId: 'r-bge',
    personaName: 'mimir@reindex-bge',
    templateId: 'tpl-gpu',
    clusterId: 'Valhalla',
    state: 'running',
    startedAt: new Date(Date.now() - 7_200_000).toISOString(),
    readyAt: new Date(Date.now() - 7_190_000).toISOString(),
    lastActivityAt: new Date(Date.now() - 120_000).toISOString(),
    connectionType: 'api',
    tokensIn: 18_000,
    tokensOut: 7_500,
    costCents: 88,
    preview: 'running bge-large-en-v1.5 over 48k docs…',
    resources: {
      cpuRequest: 4,
      cpuLimit: 8,
      cpuUsed: 3.2,
      memRequestMi: 8_192,
      memLimitMi: 16_384,
      memUsedMi: 12_200,
      gpuCount: 1,
    },
    env: {},
    events: [],
  },
  {
    id: 'aider-css-migration',
    ravnId: 'r-css',
    personaName: 'volundr@css-token-migrate',
    templateId: 'tpl-default',
    clusterId: 'Valaskjálf',
    state: 'running',
    startedAt: new Date(Date.now() - 3_600_000).toISOString(),
    readyAt: new Date(Date.now() - 3_590_000).toISOString(),
    lastActivityAt: new Date(Date.now() - 90_000).toISOString(),
    connectionType: 'cli',
    tokensIn: 16_000,
    tokensOut: 8_000,
    costCents: 32,
    preview: 'replacing hardcoded hex with token vars · 44 fi…',
    resources: {
      cpuRequest: 1,
      cpuLimit: 2,
      cpuUsed: 0.8,
      memRequestMi: 512,
      memLimitMi: 1_024,
      memUsedMi: 480,
      gpuCount: 0,
    },
    env: {},
    events: [],
  },
  {
    id: 'ravn-triggers-ui',
    ravnId: 'r-trig',
    personaName: 'volundr@ravn-ui',
    templateId: 'tpl-default',
    clusterId: 'Valaskjálf',
    state: 'running',
    startedAt: new Date(Date.now() - 10_800_000).toISOString(),
    readyAt: new Date(Date.now() - 10_790_000).toISOString(),
    lastActivityAt: new Date(Date.now() - 200_000).toISOString(),
    connectionType: 'ide',
    tokensIn: 180_000,
    tokensOut: 71_300,
    costCents: 842,
    preview: 'assistant: wiring fan-in chips into EventSubsc…',
    resources: {
      cpuRequest: 2,
      cpuLimit: 4,
      cpuUsed: 1.5,
      memRequestMi: 2_048,
      memLimitMi: 4_096,
      memUsedMi: 2_800,
      gpuCount: 0,
    },
    env: {},
    events: [],
  },
  {
    id: 'observatory-canvas-perf',
    ravnId: 'r-perf',
    personaName: 'volundr@obs-perf',
    templateId: 'tpl-default',
    clusterId: 'Valaskjálf',
    state: 'running',
    startedAt: new Date(Date.now() - 5_400_000).toISOString(),
    readyAt: new Date(Date.now() - 5_390_000).toISOString(),
    lastActivityAt: new Date(Date.now() - 300_000).toISOString(),
    connectionType: 'cli',
    tokensIn: 70_000,
    tokensOut: 26_600,
    costCents: 328,
    preview: 'running jest --watch on modified files · 12 pas…',
    resources: {
      cpuRequest: 2,
      cpuLimit: 4,
      cpuUsed: 1.0,
      memRequestMi: 2_048,
      memLimitMi: 4_096,
      memUsedMi: 1_600,
      gpuCount: 0,
    },
    env: {},
    events: [],
  },
  {
    id: 'ds-7',
    ravnId: 'r-7',
    personaName: 'skald@auth-flow',
    templateId: 'tpl-default',
    clusterId: 'Valaskjálf',
    state: 'running',
    startedAt: new Date(Date.now() - 2_400_000).toISOString(),
    readyAt: new Date(Date.now() - 2_390_000).toISOString(),
    lastActivityAt: new Date(Date.now() - 180_000).toISOString(),
    connectionType: 'cli',
    tokensIn: 8_000,
    tokensOut: 3_200,
    costCents: 18,
    preview: 'refactoring auth middleware for OIDC adapter',
    resources: {
      cpuRequest: 1,
      cpuLimit: 2,
      cpuUsed: 0.6,
      memRequestMi: 512,
      memLimitMi: 1_024,
      memUsedMi: 400,
      gpuCount: 0,
    },
    env: {},
    events: [],
  },
  {
    id: 'ds-8',
    ravnId: 'r-8',
    personaName: 'herald@api-docs',
    templateId: 'tpl-default',
    clusterId: 'Valaskjálf',
    state: 'idle',
    startedAt: new Date(Date.now() - 18_000_000).toISOString(),
    readyAt: new Date(Date.now() - 17_990_000).toISOString(),
    lastActivityAt: new Date(Date.now() - 600_000).toISOString(),
    connectionType: 'ide',
    tokensIn: 2_400,
    tokensOut: 800,
    costCents: 5,
    preview: 'writing unit tests for session lifecycle',
    resources: {
      cpuRequest: 1,
      cpuLimit: 2,
      cpuUsed: 0.05,
      memRequestMi: 512,
      memLimitMi: 1_024,
      memUsedMi: 260,
      gpuCount: 0,
    },
    env: {},
    events: [],
  },
  {
    id: 'ds-9',
    ravnId: 'r-9',
    personaName: 'bard@pipeline',
    templateId: 'tpl-default',
    clusterId: 'Valaskjálf',
    state: 'running',
    startedAt: new Date(Date.now() - 1_200_000).toISOString(),
    readyAt: new Date(Date.now() - 1_190_000).toISOString(),
    lastActivityAt: new Date(Date.now() - 45_000).toISOString(),
    connectionType: 'cli',
    tokensIn: 5_000,
    tokensOut: 2_000,
    costCents: 12,
    preview: 'implementing batch import pipeline',
    resources: {
      cpuRequest: 1,
      cpuLimit: 2,
      cpuUsed: 0.9,
      memRequestMi: 512,
      memLimitMi: 1_024,
      memUsedMi: 420,
      gpuCount: 0,
    },
    env: {},
    events: [],
  },
  // ── Original sessions (other tests depend on these) ─────
  {
    id: 'ds-1',
    ravnId: 'r1',
    personaName: 'skald',
    templateId: 'tpl-default',
    clusterId: 'cl-eitri',
    state: 'running',
    startedAt: new Date(Date.now() - 3_600_000).toISOString(),
    readyAt: new Date(Date.now() - 3_590_000).toISOString(),
    lastActivityAt: new Date(Date.now() - 60_000).toISOString(),
    connectionType: 'cli',
    tokensIn: 4_200,
    tokensOut: 1_800,
    costCents: 8,
    preview: 'Refactoring the auth middleware to use the new OIDC adapter pattern',
    resources: {
      cpuRequest: 1,
      cpuLimit: 2,
      cpuUsed: 0.4,
      memRequestMi: 512,
      memLimitMi: 1_024,
      memUsedMi: 320,
      gpuCount: 0,
      diskUsedMi: 2_048,
      diskLimitMi: 10_240,
    },
    files: { added: 3, modified: 7, deleted: 1 },
    env: {},
    events: [
      {
        ts: new Date(Date.now() - 3_600_000).toISOString(),
        kind: 'requested',
        body: 'session requested',
      },
      {
        ts: new Date(Date.now() - 3_595_000).toISOString(),
        kind: 'provisioning',
        body: 'pod scheduling',
      },
      { ts: new Date(Date.now() - 3_590_000).toISOString(), kind: 'ready', body: 'pod ready' },
      {
        ts: new Date(Date.now() - 3_580_000).toISOString(),
        kind: 'running',
        body: 'session active',
      },
    ],
  },
  {
    id: 'ds-2',
    ravnId: 'r2',
    personaName: 'herald',
    templateId: 'tpl-default',
    clusterId: 'cl-eitri',
    state: 'idle',
    startedAt: new Date(Date.now() - 7_200_000).toISOString(),
    readyAt: new Date(Date.now() - 7_190_000).toISOString(),
    lastActivityAt: new Date(Date.now() - 1_800_000).toISOString(),
    connectionType: 'ide',
    tokensIn: 600,
    tokensOut: 200,
    costCents: 2,
    preview: 'Writing unit tests for the session lifecycle state machine',
    resources: {
      cpuRequest: 1,
      cpuLimit: 2,
      cpuUsed: 0.05,
      memRequestMi: 512,
      memLimitMi: 1_024,
      memUsedMi: 280,
      gpuCount: 0,
    },
    env: { NODE_ENV: 'development' },
    events: [
      {
        ts: new Date(Date.now() - 7_200_000).toISOString(),
        kind: 'requested',
        body: 'session requested',
      },
      { ts: new Date(Date.now() - 7_190_000).toISOString(), kind: 'ready', body: 'pod ready' },
      {
        ts: new Date(Date.now() - 1_800_000).toISOString(),
        kind: 'idle',
        body: 'no activity detected',
      },
    ],
  },
  {
    id: 'ds-3',
    ravnId: 'r3',
    personaName: 'bard',
    templateId: 'tpl-default',
    clusterId: 'cl-eitri',
    state: 'provisioning',
    startedAt: new Date(Date.now() - 120_000).toISOString(),
    connectionType: 'api',
    resources: {
      cpuRequest: 2,
      cpuLimit: 4,
      cpuUsed: 0,
      memRequestMi: 1_024,
      memLimitMi: 2_048,
      memUsedMi: 0,
      gpuCount: 1,
    },
    env: {},
    events: [
      {
        ts: new Date(Date.now() - 120_000).toISOString(),
        kind: 'requested',
        body: 'session requested',
      },
      {
        ts: new Date(Date.now() - 90_000).toISOString(),
        kind: 'provisioning',
        body: 'pod scheduling',
      },
    ],
  },
  {
    id: 'ds-4',
    ravnId: 'r4',
    personaName: 's-4855',
    templateId: 'tpl-default',
    clusterId: 'cl-eitri',
    state: 'failed',
    startedAt: new Date(Date.now() - 86_400_000).toISOString(),
    terminatedAt: new Date(Date.now() - 86_000_000).toISOString(),
    resources: {
      cpuRequest: 1,
      cpuLimit: 2,
      cpuUsed: 0,
      memRequestMi: 512,
      memLimitMi: 1_024,
      memUsedMi: 0,
      gpuCount: 0,
    },
    env: {},
    events: [
      {
        ts: new Date(Date.now() - 86_400_000).toISOString(),
        kind: 'requested',
        body: 'session requested',
      },
      {
        ts: new Date(Date.now() - 86_000_000).toISOString(),
        kind: 'failed',
        body: 'CredentialNotFound: google-key scope=global — key rotation in progress',
      },
    ],
  },
  {
    id: 'ds-5',
    ravnId: 'r5',
    personaName: 'scout',
    templateId: 'tpl-default',
    clusterId: 'cl-eitri',
    state: 'terminated',
    startedAt: new Date(Date.now() - 172_800_000).toISOString(),
    readyAt: new Date(Date.now() - 172_790_000).toISOString(),
    terminatedAt: new Date(Date.now() - 43_200_000).toISOString(),
    resources: {
      cpuRequest: 1,
      cpuLimit: 2,
      cpuUsed: 0,
      memRequestMi: 512,
      memLimitMi: 1_024,
      memUsedMi: 0,
      gpuCount: 0,
    },
    env: {},
    events: [
      {
        ts: new Date(Date.now() - 172_800_000).toISOString(),
        kind: 'requested',
        body: 'session requested',
      },
      { ts: new Date(Date.now() - 172_790_000).toISOString(), kind: 'ready', body: 'pod ready' },
      {
        ts: new Date(Date.now() - 43_200_000).toISOString(),
        kind: 'terminated',
        body: 'TTL expired — session terminated',
      },
    ],
  },
  {
    id: 'ds-2',
    ravnId: 'r1',
    personaName: 'skald',
    sagaId: 'saga-auth',
    templateId: 'tpl-default',
    clusterId: 'cl-eitri',
    state: 'terminated',
    startedAt: '2026-03-01T10:00:00Z',
    readyAt: '2026-03-01T10:00:30Z',
    terminatedAt: '2026-03-01T11:00:00Z',
    resources: {
      cpuRequest: 1,
      cpuLimit: 2,
      cpuUsed: 0,
      memRequestMi: 512,
      memLimitMi: 1_024,
      memUsedMi: 0,
      gpuCount: 0,
    },
    env: {},
    events: [
      { ts: '2026-03-01T10:00:00Z', kind: 'ready', body: 'pod ready' },
      { ts: '2026-03-01T11:00:00Z', kind: 'terminated', body: 'session ended by user' },
    ],
  },
  {
    id: 'ds-3',
    ravnId: 'r2',
    personaName: 'bard',
    sagaId: 'saga-api',
    templateId: 'tpl-gpu',
    clusterId: 'cl-brokkr',
    state: 'failed',
    startedAt: '2026-03-10T08:00:00Z',
    terminatedAt: '2026-03-10T08:05:00Z',
    resources: {
      cpuRequest: 2,
      cpuLimit: 4,
      cpuUsed: 0,
      memRequestMi: 2_048,
      memLimitMi: 4_096,
      memUsedMi: 0,
      gpuCount: 1,
    },
    env: {},
    events: [{ ts: '2026-03-10T08:05:00Z', kind: 'failed', body: 'OOMKilled' }],
  },
  {
    id: 'ds-4b',
    ravnId: 'r2',
    personaName: 'bard',
    templateId: 'tpl-default',
    clusterId: 'cl-eitri',
    state: 'terminated',
    startedAt: '2026-04-01T09:00:00Z',
    readyAt: '2026-04-01T09:00:45Z',
    terminatedAt: '2026-04-01T17:00:00Z',
    resources: {
      cpuRequest: 1,
      cpuLimit: 2,
      cpuUsed: 0,
      memRequestMi: 512,
      memLimitMi: 1_024,
      memUsedMi: 0,
      gpuCount: 0,
    },
    env: {},
    events: [
      { ts: '2026-04-01T09:00:00Z', kind: 'ready', body: 'pod ready' },
      { ts: '2026-04-01T17:00:00Z', kind: 'terminated', body: 'idle timeout' },
    ],
  },
];

const SEED_SESSION_DEFINITIONS: SessionDefinition[] = [
  {
    key: 'skuldClaude',
    displayName: 'Claude Code',
    description: 'Anthropic Claude-powered coding agent with full tool access.',
    labels: ['anthropic', 'coding'],
    defaultModel: 'claude-sonnet-4-6',
    compatibleProviders: ['anthropic'],
  },
  {
    key: 'skuldClaudeInteractive',
    displayName: 'Claude Code Interactive',
    description: 'Claude Code running in a tmux-backed interactive terminal.',
    labels: ['anthropic', 'coding', 'interactive'],
    defaultModel: 'claude-sonnet-4-6',
    compatibleProviders: ['anthropic'],
  },
  {
    key: 'skuldCodex',
    displayName: 'Codex',
    description: 'OpenAI Codex-powered coding agent for autonomous tasks.',
    labels: ['openai', 'coding'],
    defaultModel: 'gpt-5.5',
    compatibleProviders: ['openai'],
  },
  {
    key: 'skuldOpenCode',
    displayName: 'OpenCode',
    description: 'Model-neutral AI coding agent — Claude, OpenAI, Gemini, local',
    labels: ['session', 'opencode'],
    defaultModel: '',
    compatibleProviders: [],
  },
];

// ---------------------------------------------------------------------------
// IVolundrService mock
// ---------------------------------------------------------------------------

const SYSTEM_LAUNCH_SPECS: VolundrLaunchSpec[] = [
  {
    name: 'standard-claude',
    scope: 'system',
    id: null,
    description: 'Default Claude Code session launched through Forge.',
    isDefault: true,
    sessionDefinition: 'skuldClaude',
    workloadType: 'skuld-claude',
    model: 'claude-sonnet-4-6',
    systemPrompt: null,
    resourceConfig: { cpu: '1', memory: '2Gi', gpu: '0' },
    mcpServers: [],
    envVars: {},
    envSecretRefs: [],
    workloadConfig: {},
    repos: [],
    source: null,
    setupScripts: [],
    workspaceLayout: {},
    cliTool: 'claude',
    terminalSidecar: { enabled: false, allowedCommands: [] },
    skills: [],
    rules: [],
    integrationIds: [],
    createdAt: '2026-01-01T00:00:00Z',
    updatedAt: '2026-01-01T00:00:00Z',
  },
  {
    name: 'standard-codex',
    scope: 'system',
    id: null,
    description: 'Default Codex session launched through Forge.',
    isDefault: false,
    sessionDefinition: 'skuldCodex',
    workloadType: 'skuld-codex',
    model: 'gpt-5.6-terra',
    systemPrompt: null,
    resourceConfig: { cpu: '1', memory: '2Gi', gpu: '0' },
    mcpServers: [],
    envVars: {},
    envSecretRefs: [],
    workloadConfig: {},
    repos: [],
    source: null,
    setupScripts: [],
    workspaceLayout: {},
    cliTool: 'codex',
    terminalSidecar: { enabled: false, allowedCommands: [] },
    skills: [],
    rules: [],
    integrationIds: [],
    createdAt: '2026-01-01T00:00:00Z',
    updatedAt: '2026-01-01T00:00:00Z',
  },
];

const SEED_EXTERNAL_SESSIONS: ExternalSession[] = [
  {
    provider: 'claude-code',
    harness: 'claude',
    externalId: 'ext-claude-1',
    workspacePath: '~/code/niuu/volundr',
    title: 'refactor session imports',
    model: 'claude-sonnet',
    createdAt: '2026-06-01T08:00:00Z',
    updatedAt: '2026-06-01T09:30:00Z',
    live: true,
    workspaceExists: true,
    workspaceAllowed: true,
    importedSessionId: null,
  },
  {
    provider: 'codex',
    harness: 'codex',
    externalId: 'ext-codex-1',
    workspacePath: '~/code/scratch/old-spike',
    title: '',
    model: 'gpt-5-codex',
    createdAt: null,
    updatedAt: '2026-05-20T12:00:00Z',
    live: false,
    workspaceExists: false,
    workspaceAllowed: true,
    importedSessionId: null,
  },
  {
    provider: 'claude-code',
    harness: 'claude',
    externalId: 'ext-claude-denied',
    workspacePath: '/etc/forbidden',
    title: 'session outside the mount allowlist',
    model: 'claude-sonnet',
    createdAt: '2026-05-28T10:00:00Z',
    updatedAt: '2026-05-28T11:00:00Z',
    live: false,
    workspaceExists: true,
    workspaceAllowed: false,
    importedSessionId: null,
  },
];

const SEED_PROJECTS: ForgeProject[] = [
  {
    id: 'project-yggdrasil',
    name: 'Yggdrasil',
    slug: 'yggdrasil',
    status: 'active',
    brief: 'The residents that keep the clusters.',
    repo_url: '',
    revision: 1,
  },
];

/** The team catalog the mock offers: Slack and Linear install as apps, Jira as a service account. */
const MOCK_TEAM_CATALOG: TeamCatalogEntry[] = [
  {
    slug: 'slack',
    name: 'Slack',
    description: 'Team notifications as a Slack bot',
    icon: 'slack',
    integration_type: 'messaging',
    config_schema: {
      properties: { channel: { label: 'Team channel', type: 'string' } },
    },
    team_install: 'oauth',
  },
  {
    slug: 'linear',
    name: 'Linear',
    description: 'Issues as the team bot',
    icon: 'linear',
    integration_type: 'issue_tracker',
    config_schema: { properties: {} },
    team_install: 'oauth',
  },
  {
    slug: 'jira',
    name: 'Jira',
    description: 'Issues through a service account',
    icon: 'jira',
    integration_type: 'issue_tracker',
    config_schema: {
      required: ['site_url', 'cloud_id'],
      properties: {
        site_url: { label: 'Site URL', type: 'url' },
        cloud_id: { label: 'Cloud ID', type: 'string' },
        project_key: { label: 'Default project key', type: 'string' },
      },
    },
    team_install: 'client_credentials',
  },
];

/** How many uses the mock returns per page, so paging is exercised with few rows. */
const MOCK_USAGE_PAGE_SIZE = 3;

export function createMockVolundrService(): IVolundrService {
  const sessions = [...SEED_SESSIONS];
  let teamsStarted = 0;
  const projects = SEED_PROJECTS.map((project) => ({ ...project }));
  const memoryMounts = new Map<string, ProjectMemoryMount[]>();
  /** Project members by project id; every seeded project starts with its creator as owner. */
  const projectMembers = new Map<string, ProjectMember[]>(
    projects.map((project) => [
      project.id,
      [
        {
          project_id: project.id,
          user_id: 'u1',
          role: 'owner',
          expertise: '',
          skills: [],
          display_name: 'Dev',
          email: 'dev@niuu.world',
        },
      ],
    ]),
  );
  /** People of the mock org who can be added to a project. */
  const orgPeople = [
    { user_id: 'alice', display_name: 'Alice Lindqvist', email: 'alice@example.com' },
    { user_id: 'bram', display_name: 'Bram Koster', email: 'bram@example.com' },
  ];
  /** The chats' per-session grants: session id -> people invited into it. */
  const chatParticipants = new Map<string, SessionParticipant[]>();
  const participantsOf = (sessionId: string): SessionParticipant[] => {
    const held = chatParticipants.get(sessionId) ?? [];
    chatParticipants.set(sessionId, held);
    return held;
  };
  const membersOf = (projectId: string): ProjectMember[] => {
    const members = projectMembers.get(projectId);
    if (!members) throw new Error('Project not found');
    return members;
  };
  /** Team integrations, routes and uses by project id; the seed project has a Slack install. */
  const teamIntegrations = new Map<string, TeamIntegration[]>();
  const teamRoutes = new Map<string, TeamRoute[]>();
  const teamUsage = new Map<string, TeamIntegrationUse[]>();
  const seedTeamId = 'conn-slack-team';
  teamIntegrations.set('project-yggdrasil', [
    {
      id: seedTeamId,
      slug: 'slack',
      integration_type: 'messaging',
      config: { channel: '#eng' },
      enabled: true,
      connected_by: 'u1',
      created_at: '2026-11-01T09:00:00Z',
      updated_at: '2026-11-01T09:00:00Z',
    },
  ]);
  teamUsage.set(
    'project-yggdrasil',
    ['5', '4', '3', '2', '1'].map((n) => ({
      connection_id: seedTeamId,
      action: 'post_message',
      acting_for: 'u1',
      actor: 'notifications',
      subject: `#eng message ${n}`,
      session_id: '',
      occurred_at: `2026-11-0${n}T10:00:00Z`,
    })),
  );
  const teamIntegrationsOf = (projectId: string): TeamIntegration[] => {
    membersOf(projectId);
    const existing = teamIntegrations.get(projectId);
    if (existing) return existing;
    const created: TeamIntegration[] = [];
    teamIntegrations.set(projectId, created);
    return created;
  };
  const addTeamIntegration = (
    projectId: string,
    slug: string,
    config: Record<string, unknown>,
  ): TeamIntegration => {
    const entry = MOCK_TEAM_CATALOG.find((candidate) => candidate.slug === slug);
    if (!entry) throw new Error(`Unknown integration: ${slug}`);
    const now = new Date().toISOString();
    const connection: TeamIntegration = {
      id: `conn-${slug}-${teamIntegrationsOf(projectId).length + 1}`,
      slug,
      integration_type: entry.integration_type,
      config,
      enabled: true,
      connected_by: 'u1',
      created_at: now,
      updated_at: now,
    };
    teamIntegrationsOf(projectId).push(connection);
    return connection;
  };
  const projectRevisions = new Map<string, number>();
  const secretRequests = new Map(
    SEED_SECRET_REQUESTS.map((request) => [request.id, { ...request }]),
  );
  const pendingSecretRequest = (sessionId: string, requestId: string): SecretRequest => {
    const request = secretRequests.get(requestId);
    if (!request || request.sessionId !== sessionId) {
      throw new Error(`Secret request not found: ${requestId}`);
    }
    if (request.status !== 'pending') {
      throw new Error(`Secret request ${requestId} is already ${request.status}`);
    }
    return request;
  };
  const externalSessions = SEED_EXTERNAL_SESSIONS.map((session) => ({ ...session }));
  const credentials = new Map(SEED_CREDENTIALS.map((credential) => [credential.name, credential]));
  const launchSpecs = [...SEED_LAUNCH_SPECS];
  const readStates = new Map<string, SessionReadState>();
  const readStateOf = (id: string): SessionReadState => {
    const stored = readStates.get(id);
    if (stored) return stored;
    const session = sessions.find((item) => item.id === id);
    if (!session) throw new Error('Session not found');
    return (
      session.readState ?? {
        isUnread: false,
        latestOutputSeq: 0,
        readThroughSeq: 0,
        manuallyUnread: false,
        revision: 0,
      }
    );
  };

  return {
    getFeatures: async () => ({
      localMountsEnabled: false,
      fileManagerEnabled: true,
      miniMode: false,
    }),

    getLivePreviewConfig: async () => ({
      enabled: true,
      originTemplate: 'http://{port}--{session_id}.localhost:8080',
    }),

    getSessionRuntimes: async () => [],

    ...createMockComputeHosts(),

    getSessionDefinitions: async () => [...SEED_SESSION_DEFINITIONS],

    getSessions: async () => sessions,

    getSession: async (id) => sessions.find((s) => s.id === id) ?? null,
    getRuntimeVersion: async () => ({ state: 'unknown', current: null, available: null }),

    getSessionReadState: async (id) => ({ ...readStateOf(id) }),
    changeSessionReadState: async (id, change) => {
      const current = readStateOf(id);
      if (change.expectedRevision !== current.revision) throw new SessionReadStateConflictError();
      const readThroughSeq =
        change.state === 'read'
          ? Math.max(current.readThroughSeq, change.throughSeq)
          : current.readThroughSeq;
      const manuallyUnread = change.state === 'unread';
      const next: SessionReadState = {
        ...current,
        readThroughSeq,
        manuallyUnread,
        isUnread: manuallyUnread || current.latestOutputSeq > readThroughSeq,
        revision: current.revision + 1,
      };
      readStates.set(id, next);
      return { ...next };
    },
    getActiveSessions: async () =>
      sessions.filter((s) => ['starting', 'provisioning', 'running'].includes(s.status)),

    getStats: async () => ({ ...SEED_STATS }),

    getRepos: async () => [...SEED_REPOS],
    listUserHome: async () => {
      throw new Error('Home storage requires a live cluster');
    },
    deleteUserHomePath: async () => {
      throw new Error('Home storage requires a live cluster');
    },
    getProjects: async () => projects.map((project) => ({ ...project })),
    createProject: async (name) => {
      const project: ForgeProject = {
        id: `project-${projects.length + 1}`,
        name,
        slug: name.toLowerCase().replace(/[^a-z0-9]+/g, '-'),
        status: 'active',
        brief: '',
        repo_url: '',
        revision: 1,
      };
      projects.push(project);
      projectMembers.set(project.id, [
        {
          project_id: project.id,
          user_id: 'u1',
          role: 'owner',
          expertise: '',
          skills: [],
          display_name: 'Dev',
          email: 'dev@niuu.world',
        },
      ]);
      return { ...project };
    },
    updateProject: async (project, changes) => {
      const stored = projects.find((item) => item.id === project.id);
      if (!stored) throw new Error('Project not found');
      if ((project.revision ?? 1) !== (stored.revision ?? 1))
        throw new Error('Project changed; reload before saving');
      Object.assign(stored, changes, { revision: (stored.revision ?? 1) + 1 });
      return { ...stored };
    },
    getSessionParticipants: async (sessionId) =>
      participantsOf(sessionId).map((participant) => ({ ...participant })),
    getSessionProjectPeople: async (sessionId) => {
      const projectId = sessions.find((session) => session.id === sessionId)?.coordination
        ?.projectId;
      if (!projectId) return null;
      return membersOf(projectId).map((member) => ({
        userId: member.user_id,
        displayName: member.display_name,
        projectRole: member.role,
        roomRole: roomRoleOfProjectRole(member.role),
      }));
    },
    getParticipantCandidates: async (sessionId, query) => {
      const held = new Set(participantsOf(sessionId).map((participant) => participant.userId));
      const needle = query.trim().toLowerCase();
      return orgPeople
        .filter(
          (person) =>
            !held.has(person.user_id) &&
            (!needle ||
              person.display_name.toLowerCase().includes(needle) ||
              person.email.toLowerCase().includes(needle)),
        )
        .map((person) => ({
          userId: person.user_id,
          displayName: person.display_name,
          email: person.email,
        }));
    },
    getTeamInviteCandidates: async (query) => {
      const needle = query.trim().toLowerCase();
      return orgPeople
        .filter(
          (person) =>
            !needle ||
            person.display_name.toLowerCase().includes(needle) ||
            person.email.toLowerCase().includes(needle),
        )
        .map((person) => ({
          userId: person.user_id,
          displayName: person.display_name,
          email: person.email,
        }));
    },
    inviteSessionParticipant: async (sessionId, invitation) => {
      const person = orgPeople.find((candidate) => candidate.user_id === invitation.userId);
      if (!person) throw new Error('Cannot invite this user');
      const held = participantsOf(sessionId);
      const invited: SessionParticipant = {
        userId: person.user_id,
        displayName: person.display_name,
        role: invitation.role,
        status: 'invited',
        invitedBy: 'u1',
        expiresAt: null,
      };
      const index = held.findIndex((participant) => participant.userId === invitation.userId);
      if (index >= 0 && held[index]?.status === 'active')
        throw new Error('That person is already in this chat; remove them first to change role');
      if (index >= 0) held[index] = invited;
      else held.push(invited);
      return { ...invited };
    },
    acceptSessionInvitation: async (sessionId) => {
      const mine = participantsOf(sessionId).find(
        (participant) => participant.userId === 'u1' && participant.status === 'invited',
      );
      if (!mine) throw new Error('No invitation to accept');
      mine.status = 'active';
      return { ...mine };
    },
    removeSessionParticipant: async (sessionId, userId) => {
      const held = participantsOf(sessionId);
      const index = held.findIndex((participant) => participant.userId === userId);
      if (index < 0) throw new Error('That person is not in this chat');
      held.splice(index, 1);
    },
    getProjectMembers: async (project) => membersOf(project.id).map((member) => ({ ...member })),
    getProjectMemberCandidates: async (project, query) => {
      const taken = new Set(membersOf(project.id).map((member) => member.user_id));
      const needle = query.trim().toLowerCase();
      return orgPeople.filter(
        (person) =>
          !taken.has(person.user_id) &&
          (!needle ||
            person.display_name.toLowerCase().includes(needle) ||
            person.email.toLowerCase().includes(needle)),
      );
    },
    addProjectMember: async (project, member) => {
      const members = membersOf(project.id);
      const person = orgPeople.find((candidate) => candidate.user_id === member.userId);
      if (!person) throw new Error('Cannot add this person to the project');
      if (members.some((existing) => existing.user_id === member.userId))
        throw new Error('That person is already a member of this project');
      const added: ProjectMember = {
        project_id: project.id,
        ...person,
        role: member.role,
        expertise: member.expertise ?? '',
        skills: [],
      };
      members.push(added);
      return { ...added };
    },
    updateProjectMember: async (project, userId, change) => {
      const members = membersOf(project.id);
      const member = members.find((existing) => existing.user_id === userId);
      if (!member) throw new Error('That person is not a member of this project');
      const owners = members.filter((existing) => existing.role === 'owner');
      if (change.role && change.role !== 'owner' && member.role === 'owner' && owners.length === 1)
        throw new Error('A project needs at least one owner');
      Object.assign(member, change);
      return { ...member };
    },
    removeProjectMember: async (project, userId) => {
      const members = membersOf(project.id);
      const index = members.findIndex((existing) => existing.user_id === userId);
      if (index < 0) throw new Error('That person is not a member of this project');
      const owners = members.filter((existing) => existing.role === 'owner');
      if (members[index]?.role === 'owner' && owners.length === 1)
        throw new Error('A project needs at least one owner');
      members.splice(index, 1);
    },
    getProjectTeamState: async () => ({
      home: true,
      home_instance_id: '',
      guild: true,
      sync: { pending: false, synced_at: '2026-11-01T10:00:00Z', error: '' },
    }),
    getTeamIntegrationCatalog: async (project) => {
      membersOf(project.id);
      return MOCK_TEAM_CATALOG.map((entry) => ({ ...entry }));
    },
    getTeamIntegrations: async (project) =>
      teamIntegrationsOf(project.id).map((connection) => ({ ...connection })),
    connectTeamServiceAccount: async (project, connect) => {
      const entry = MOCK_TEAM_CATALOG.find((candidate) => candidate.slug === connect.slug);
      if (entry?.team_install !== 'client_credentials')
        throw new Error('This integration is not installed with a service account');
      const missing = (entry.config_schema.required ?? []).filter((key) => !connect.config[key]);
      if (missing.length > 0) throw new Error(`Missing settings: ${missing.join(', ')}`);
      return { ...addTeamIntegration(project.id, connect.slug, connect.config) };
    },
    // The mock completes the provider approval at once: the install exists when the url is issued.
    startTeamOAuth: async (project, slug, config) => {
      const entry = MOCK_TEAM_CATALOG.find((candidate) => candidate.slug === slug);
      if (entry?.team_install !== 'oauth')
        throw new Error('This integration is not an app install');
      addTeamIntegration(project.id, slug, config);
      return { url: `https://${slug}.example.com/oauth/authorize?team=${project.id}` };
    },
    updateTeamIntegration: async (project, connectionId, change) => {
      const connection = teamIntegrationsOf(project.id).find((item) => item.id === connectionId);
      if (!connection) throw new Error('That integration is not connected to this project');
      Object.assign(connection, change);
      return { ...connection };
    },
    removeTeamIntegration: async (project, connectionId) => {
      const connections = teamIntegrationsOf(project.id);
      const index = connections.findIndex((item) => item.id === connectionId);
      if (index < 0) throw new Error('That integration is not connected to this project');
      connections.splice(index, 1);
      teamRoutes.set(
        project.id,
        (teamRoutes.get(project.id) ?? []).filter((route) => route.connection_id !== connectionId),
      );
    },
    getTeamRoutes: async (project) => {
      membersOf(project.id);
      return (teamRoutes.get(project.id) ?? []).map((route) => ({ ...route }));
    },
    setTeamRoute: async (project, event, change) => {
      if (!teamIntegrationsOf(project.id).some((item) => item.id === change.connection_id))
        throw new Error('That integration is not connected to this project');
      const route: TeamRoute = { event, ...change };
      teamRoutes.set(project.id, [
        ...(teamRoutes.get(project.id) ?? []).filter((existing) => existing.event !== event),
        route,
      ]);
      return { ...route };
    },
    removeTeamRoute: async (project, event) => {
      membersOf(project.id);
      teamRoutes.set(
        project.id,
        (teamRoutes.get(project.id) ?? []).filter((route) => route.event !== event),
      );
    },
    getProjectMemoryMounts: async (project) =>
      (memoryMounts.get(project.id) ?? []).map((mount) => ({ ...mount })),
    addProjectMemoryMount: async (project, mount) => {
      const mounts = memoryMounts.get(project.id) ?? [];
      if (mounts.some((existing) => existing.name === mount.name))
        throw new Error(`Project already mounts a memory named ${mount.name}`);
      const now = new Date().toISOString();
      const added = {
        name: mount.name,
        registry_entry_id: mount.registryEntryId,
        access: mount.access,
        write_prefixes: [],
        added_by: 'mock-user',
        created_at: now,
        updated_at: now,
      };
      memoryMounts.set(project.id, [...mounts, added]);
      return { ...added };
    },
    removeProjectMemoryMount: async (project, name) => {
      memoryMounts.set(
        project.id,
        (memoryMounts.get(project.id) ?? []).filter((mount) => mount.name !== name),
      );
    },
    getTeamIntegrationUsage: async (project, before) => {
      membersOf(project.id);
      const uses = (teamUsage.get(project.id) ?? []).filter(
        (use) => !before || (use.occurred_at ?? '') < before,
      );
      const items = uses.slice(0, MOCK_USAGE_PAGE_SIZE);
      const last = items[items.length - 1];
      return {
        items: items.map((use) => ({ ...use })),
        next_before: uses.length > items.length && last ? last.occurred_at : null,
      };
    },
    getSessionProject: async (id) => {
      const session = sessions.find((item) => item.id === id);
      if (!session) throw new Error('Session not found');
      return {
        sessionId: id,
        revision: projectRevisions.get(id) ?? 0,
        projectId: session.coordination?.projectId ?? null,
        role: session.coordination?.role,
      };
    },
    assignSessionProject: async (id, assignment) => {
      const session = sessions.find((item) => item.id === id);
      if (!session) throw new Error('Session not found');
      const revision = projectRevisions.get(id) ?? 0;
      if (revision !== assignment.expectedRevision)
        throw new Error('Session project changed; reload before assigning');
      if (session.coordination?.role === 'coordinator')
        throw new Error('Create a coordinator in the destination project');
      session.coordination = {
        projectId: assignment.projectId,
        role: session.coordination?.role ?? 'worker',
      };
      projectRevisions.set(id, revision + 1);
      return {
        sessionId: id,
        revision: revision + 1,
        projectId: assignment.projectId,
        role: session.coordination.role,
      };
    },
    getTargets: async () => [
      {
        id: 'mock-volundr-default',
        slug: 'mock-volundr-default',
        name: 'Mock Volundr',
        baseUrl: 'http://127.0.0.1:8181',
        enabled: true,
        isDefault: true,
        visibility: 'system',
        tags: ['local', 'default'],
      },
      {
        id: 'mock-volundr-gpu',
        slug: 'mock-volundr-gpu',
        name: 'Mock Volundr GPU',
        baseUrl: 'http://127.0.0.1:8282',
        enabled: true,
        isDefault: false,
        visibility: 'system',
        tags: ['gpu', 'batch'],
      },
    ],

    subscribe: (callback) => {
      callback(sessions);
      return () => {};
    },

    subscribeStats: (_callback) => () => {},

    getLaunchSpecs: async (scope) => {
      if (scope === 'system') return [...SYSTEM_LAUNCH_SPECS];
      if (scope === 'user') return [...launchSpecs];
      return [...SYSTEM_LAUNCH_SPECS, ...launchSpecs];
    },
    getLaunchSpec: async (ref) =>
      launchSpecs.find((spec) => spec.id === ref) ??
      SYSTEM_LAUNCH_SPECS.find((spec) => spec.name === ref) ??
      null,
    saveLaunchSpec: async (spec) => {
      const saved: VolundrLaunchSpec = {
        ...spec,
        scope: 'user',
        id: spec.id ?? `spec-${Date.now()}`,
        createdAt: new Date().toISOString(),
        updatedAt: new Date().toISOString(),
      };
      const existingIndex = launchSpecs.findIndex((s) => s.id === saved.id);
      if (existingIndex >= 0) {
        launchSpecs[existingIndex] = saved;
      } else {
        launchSpecs.push(saved);
      }
      return saved;
    },
    deleteLaunchSpec: async () => {},

    getAvailableMcpServers: async () => [...SEED_MCP_SERVERS],
    getAvailableSecrets: async () => [],
    createSecret: async (name) => ({ name, keys: [] }),
    getClusterResources: async () => SEED_CLUSTER_RESOURCES,

    startSession: async (config) => ({
      id: 'sess-new',
      name: config.name,
      source: config.source,
      status: 'starting',
      model: config.model,
      lastActive: Date.now(),
      messageCount: 0,
      tokensUsed: 0,
      instanceId:
        config.instanceId ??
        (config.targetTags?.includes('gpu') ? 'mock-volundr-gpu' : 'mock-volundr-default'),
      instanceName: config.instanceId
        ? 'Selected Mock Volundr'
        : config.targetTags?.includes('gpu')
          ? 'Mock Volundr GPU'
          : 'Mock Volundr',
    }),

    startTeam: async (request) => {
      if (request.members.filter((member) => member.lead).length !== 1) {
        throw new Error('A team has exactly one lead');
      }
      const taskTo = request.task?.trim() ? (request.taskTo ?? null) : null;
      if (request.task?.trim() && !request.taskTo) {
        throw new Error('A team started with a task says who gets it: the lead or everyone');
      }
      const rootId = `team-${teamsStarted + 1}`;
      teamsStarted += 1;
      const common = {
        source: request.source,
        status: 'starting' as const,
        lastActive: Date.now(),
        messageCount: 0,
        tokensUsed: 0,
        instanceId: request.instanceId ?? 'mock-volundr-default',
        instanceName: request.instanceId ? 'Selected Mock Volundr' : 'Mock Volundr',
      };
      const root: VolundrSession = {
        ...common,
        id: rootId,
        name: request.name,
        model: request.members.find((member) => member.lead)?.model ?? '',
        team: { taskTo },
        // An invitee counts once they have joined.
        peopleCount: 1,
      };
      const members: VolundrSession[] = request.members.map((member, index) => ({
        ...common,
        id: `${rootId}-member-${index + 1}`,
        name: `${request.name}-${member.personaName || `agent-${index + 1}`}`,
        model: member.model,
        sessionDefinition: member.definition,
        personaName: member.personaName || undefined,
        hostedBy: rootId,
        teamMember: { lead: member.lead },
      }));
      sessions.push(root, ...members);
      for (const userId of request.invitees ?? []) {
        const person = orgPeople.find((candidate) => candidate.user_id === userId);
        if (!person) throw new Error('Cannot invite this user');
        participantsOf(rootId).push({
          userId,
          displayName: person.display_name,
          role: 'viewer',
          status: 'invited',
          invitedBy: 'u1',
          expiresAt: null,
        });
      }
      return { session: root, members };
    },

    getSessionMembers: async (sessionId) => {
      const session = sessions.find((item) => item.id === sessionId);
      if (!session) throw new Error('Session not found');
      const hosted = sessions.filter((item) => item.hostedBy === sessionId);
      const agentSessions = session.team ? hosted : [session];
      return {
        agents: agentSessions.map((agent) => ({
          sessionId: agent.id,
          name: agent.name,
          personaName: agent.personaName ?? '',
          model: agent.model,
          definition: agent.sessionDefinition ?? null,
          status: agent.status,
          lead: agent.teamMember?.lead === true,
        })),
        people: [
          {
            userId: session.ownerId ?? 'u1',
            displayName: 'Dev',
            role: 'owner',
            status: 'active',
            online: session.status === 'running' ? true : null,
          },
          ...participantsOf(sessionId).map((grant) => ({
            userId: grant.userId,
            displayName: grant.displayName,
            role: grant.role,
            status: grant.status,
            online: session.status === 'running' && grant.status === 'active' ? false : null,
          })),
        ],
      };
    },

    evaluatePermissionAutoApproval: async (_sessionId, request) => ({
      canAutoApprove: Boolean(request.command?.startsWith('./start-dev')),
      reason: request.command?.startsWith('./start-dev') ? 'allowed' : 'no_allowlist_match',
      command: request.command ?? null,
      delaySeconds: 5,
      matchedPattern: request.command?.startsWith('./start-dev') ? '^\\s*\\./start-dev' : null,
    }),

    connectSession: async (config) => ({
      id: 'sess-ext',
      name: config.name,
      source: { type: 'git', repo: config.hostname, branch: 'main' },
      status: 'running',
      model: 'unknown',
      lastActive: Date.now(),
      messageCount: 0,
      tokensUsed: 0,
      origin: 'manual',
      hostname: config.hostname,
    }),

    updateSession: async (_id, updates) => ({ ...sessions[0]!, ...updates }),
    forkSession: async (sessionId, name) => {
      const parent = sessions.find((session) => session.id === sessionId);
      if (!parent) throw new Error(`Session not found: ${sessionId}`);
      const child: VolundrSession = {
        ...parent,
        id: `${parent.id}-side-${sessions.length}`,
        name,
        status: 'starting',
        messageCount: 0,
        tokensUsed: 0,
        lastActive: Date.now(),
      };
      sessions.unshift(child);
      return child;
    },

    stopSession: async () => {},
    resumeSession: async () => {},
    deleteSession: async () => {},
    archiveSession: async () => {},
    archiveStoppedSessions: async () => [],
    getSecretRequest: async (sessionId, requestId) => {
      const request = secretRequests.get(requestId);
      if (!request || request.sessionId !== sessionId) {
        throw new Error(`Secret request not found: ${requestId}`);
      }
      return { ...request };
    },
    fulfillSecretRequest: async (sessionId, requestId, { keep }) => {
      const request = pendingSecretRequest(sessionId, requestId);
      // The mock keeps no value: it records only the decision.
      request.status = 'fulfilled';
      request.keep = keep;
      request.credentialName =
        keep === 'saved' ? request.name.toLowerCase().replace(/_/g, '-') : null;
      return { ...request };
    },
    declineSecretRequest: async (sessionId, requestId) => {
      const request = pendingSecretRequest(sessionId, requestId);
      request.status = 'declined';
      return { ...request };
    },
    restoreSession: async () => {},
    listArchivedSessions: async () => [],

    listExternalSessions: async () => externalSessions.map((session) => ({ ...session })),
    importExternalSession: async (provider, externalId, name) => {
      const external = externalSessions.find(
        (session) => session.provider === provider && session.externalId === externalId,
      );
      if (!external) {
        throw new Error(`Unknown external session: ${provider}/${externalId}`);
      }
      if (!external.workspaceExists) {
        throw new Error(`Workspace directory missing for ${externalId}`);
      }
      if (!external.workspaceAllowed) {
        throw new Error(`Workspace for ${externalId} is outside the allowed mount prefixes`);
      }
      if (external.importedSessionId) {
        throw new Error(`External session ${externalId} already imported`);
      }
      const imported: VolundrSession = {
        id: `sess-imported-${externalId}`,
        name: name ?? (external.title.trim() || external.externalId),
        source: { type: 'git', repo: external.workspacePath, branch: 'main' },
        status: 'stopped',
        model: external.model,
        lastActive: Date.now(),
        messageCount: 0,
        tokensUsed: 0,
        origin: external.harness,
        externalSessionId: external.externalId,
      };
      external.importedSessionId = imported.id;
      sessions.push(imported);
      return imported;
    },

    getConversationHistory: async () => ({ turns: [] }),
    getConversationTurn: async (_sessionId, turnId) => {
      throw new Error(`The mock conversation has no turn ${turnId}`);
    },
    getMessages: async () => [],
    sendMessage: async (sessionId, _content, options): Promise<SessionMessageDelivery> => ({
      status: 'delivered',
      requestId: options?.requestId ?? `mock-request-${Date.now()}`,
      sessionId,
    }),
    subscribeMessages: () => () => {},

    getLogs: async () => [],
    subscribeLogs: () => () => {},
    getAggregatedLogs: async () => ({ lines: [], participants: [] }),
    subscribeAggregatedLogs: () => () => {},

    getCodeServerUrl: async () => null,

    getChronicle: async () => null,
    subscribeChronicle: () => () => {},
    getSessionTrace: async () => null,
    getSessionTraceSummary: async () => null,

    getPullRequests: async () => [],
    createPullRequest: async (_sessionId, title = 'Draft PR') => ({
      number: 1,
      title,
      url: 'https://github.com/niuulabs/volundr/pull/1',
      repoUrl: 'github.com/niuulabs/volundr',
      provider: 'github',
      sourceBranch: 'feat/new',
      targetBranch: 'main',
      status: 'open',
    }),
    mergePullRequest: async () => ({ merged: true }),
    getCIStatus: async () => 'unknown',

    getSessionMcpServers: async () => [],

    searchTrackerIssues: async (query) =>
      SEED_TRACKER_ISSUES.filter(
        (issue) =>
          issue.identifier.toLowerCase().includes(query.toLowerCase()) ||
          issue.title.toLowerCase().includes(query.toLowerCase()),
      ),
    getProjectRepoMappings: async () => [],
    updateTrackerIssueStatus: async (issueId, status) => ({
      id: issueId,
      identifier: 'NIU-?',
      title: 'mock issue',
      status,
      url: '',
    }),

    getIdentity: async () => ({
      userId: 'u1',
      email: 'dev@niuu.world',
      tenantId: 't1',
      roles: ['user'],
      displayName: 'Dev',
      status: 'active',
    }),

    listUsers: async () => [],

    getTenants: async () => [],
    getTenant: async () => null,
    createTenant: async (data) => ({
      id: `tenant-${Date.now()}`,
      path: `/${data.name}`,
      name: data.name,
      tier: data.tier,
      maxSessions: data.maxSessions,
      maxStorageGb: data.maxStorageGb,
    }),
    deleteTenant: async () => {},
    updateTenant: async (id, data) => ({
      id,
      path: `/${id}`,
      name: id,
      tier: data.tier ?? 'free',
      maxSessions: data.maxSessions ?? 5,
      maxStorageGb: data.maxStorageGb ?? 10,
    }),
    getTenantMembers: async () => [],
    reprovisionUser: async (userId) => ({ success: true, userId, errors: [] }),
    reprovisionTenant: async () => [],

    getUserCredentials: async () => [],
    storeUserCredential: async () => {},
    deleteUserCredential: async () => {},
    getTenantCredentials: async () => [],
    storeTenantCredential: async () => {},
    deleteTenantCredential: async () => {},

    getIntegrationCatalog: async () => [...SEED_INTEGRATION_CATALOG],
    getIntegrations: async () => [...SEED_INTEGRATIONS],
    createIntegration: async () => ({
      id: `int-${Date.now()}`,
      createdAt: new Date().toISOString(),
      updatedAt: new Date().toISOString(),
    }),
    deleteIntegration: async () => {},
    testIntegration: async () => ({ success: true }),

    getCredentials: async (type?: SecretType): Promise<StoredCredential[]> => {
      const rows = Array.from(credentials.values());
      return type ? rows.filter((credential) => credential.secretType === type) : rows;
    },
    getCredential: async (name) => credentials.get(name) ?? null,
    createCredential: async (req) => {
      const created = {
        id: `cred-${Date.now()}`,
        name: req.name,
        secretType: req.secretType,
        keys: Object.keys(req.data),
        scope: 'global',
        used: 0,
        metadata: req.metadata ?? {},
        createdAt: new Date().toISOString(),
        updatedAt: 'just now',
      };
      credentials.set(created.name, created);
      return created;
    },
    deleteCredential: async (name) => {
      credentials.delete(name);
    },
    getCredentialTypes: async () => [],

    listWorkspaces: async (status) =>
      status
        ? SEED_WORKSPACES.filter((workspace) => workspace.status === status)
        : [...SEED_WORKSPACES],
    listAllWorkspaces: async () => [],
    restoreWorkspace: async () => {},
    deleteWorkspace: async () => {},
    bulkDeleteWorkspaces: async () => ({ deleted: 0, failed: [] }),

    getAdminSettings: async () => ({
      storage: { homeEnabled: false, fileManagerEnabled: false },
    }),
    updateAdminSettings: async () => ({
      storage: { homeEnabled: false, fileManagerEnabled: false },
    }),

    getFeatureModules: async (): Promise<FeatureModule[]> => [],
    toggleFeature: async (key, enabled): Promise<FeatureModule> => ({
      key,
      label: key,
      icon: '',
      scope: 'user',
      enabled,
      defaultEnabled: false,
      adminOnly: false,
      order: 0,
    }),
    getUserFeaturePreferences: async () => [],
    updateUserFeaturePreferences: async (prefs) => prefs,

    listTokens: async () => [],
    createToken: async (name) => ({
      id: `pat-${Date.now()}`,
      name,
      token: 'mock-pat-token',
      createdAt: new Date().toISOString(),
    }),
    revokeToken: async () => {},
  };
}

// ---------------------------------------------------------------------------
// IClusterAdapter mock
// ---------------------------------------------------------------------------

export function createMockClusterAdapter(): IClusterAdapter {
  const clusters = [...SEED_CLUSTERS];
  return {
    getClusters: async () => clusters,
    getCluster: async (id) => clusters.find((c) => c.id === id) ?? null,
  };
}

// ---------------------------------------------------------------------------
// ISessionStore mock
// ---------------------------------------------------------------------------

export function createMockSessionStore(): ISessionStore {
  let sessions = [...SEED_DOMAIN_SESSIONS];
  const listeners: Array<(sessions: Session[]) => void> = [];

  function notify() {
    for (const cb of listeners) cb(sessions);
  }

  return {
    getSession: async (id) => sessions.find((s) => s.id === id) ?? null,

    listSessions: async (filters) => {
      if (!filters) return sessions;
      return sessions.filter((s) => {
        if (filters.state && s.state !== filters.state) return false;
        if (filters.clusterId && s.clusterId !== filters.clusterId) return false;
        if (filters.ravnId && s.ravnId !== filters.ravnId) return false;
        return true;
      });
    },

    createSession: async (spec) => {
      const session: Session = {
        ...spec,
        id: `ds-${Date.now()}`,
        events: [],
      };
      sessions = [...sessions, session];
      notify();
      return session;
    },

    updateSession: async (id, updates) => {
      const idx = sessions.findIndex((s) => s.id === id);
      if (idx === -1) throw new Error(`Session not found: ${id}`);
      const updated = { ...sessions[idx]!, ...updates };
      sessions = sessions.map((s) => (s.id === id ? updated : s));
      notify();
      return updated;
    },

    deleteSession: async (id) => {
      sessions = sessions.filter((s) => s.id !== id);
      notify();
    },

    subscribe: (callback) => {
      listeners.push(callback);
      callback(sessions);
      return () => {
        const i = listeners.indexOf(callback);
        if (i !== -1) listeners.splice(i, 1);
      };
    },
  };
}

// ---------------------------------------------------------------------------
// IPtyStream mock
// ---------------------------------------------------------------------------

export function createMockPtyStream(): IPtyStream {
  const subscribers = new Map<string, Array<(chunk: string) => void>>();
  const buffers = new Map<string, string>();

  function notify(sessionId: string, chunk: string) {
    for (const cb of subscribers.get(sessionId) ?? []) cb(chunk);
  }

  function buildTranscript(sessionId: string): string {
    const [baseSessionId, terminalId = 'main'] = sessionId.split('::');

    if (baseSessionId === 'laptop-volundr-local' && terminalId === 'main') {
      return [
        'workspace $ git log --oneline -5',
        'a019be2 perf: throttle pan to rAF',
        'f2b9c1a perf: quadtree cull @ 60fps',
        'c44001d chore: add perf test harness',
        '7b2adb0 obs: viewport-box math',
        '1e7bc22 obs: initial canvas skeleton',
        'workspace $ git diff --stat HEAD~1',
        ' observatory.jsx   | 248 ++++++++++++++++++++++++----',
        ' canvas/quadtree.js |  96 +++++++++',
        ' styles.css        |  10 +--',
        ' 3 files changed, 340 insertions(+), 14 deletions(-)',
        'workspace $ ',
      ].join('\r\n');
    }
    if (baseSessionId === 'laptop-volundr-local' && terminalId === 'tests') {
      return [
        'tests $ pnpm test observatory.perf.test.ts',
        ' PASS  observatory.perf.test.ts',
        '  quadtree culls off-screen entities',
        '  reduced motion pan stays under 8ms',
        '',
        ' Test Files  1 passed (1)',
        'tests $ ',
      ].join('\r\n');
    }
    if (baseSessionId === 'laptop-volundr-local' && terminalId === 'view-io') {
      return [
        'view $ jq . metrics/render.json',
        '{',
        '  "sast_findings": 0,',
        '  "deps_changed": 0,',
        '  "scope": "frontend-only"',
        '}',
        'view $ ',
      ].join('\r\n');
    }
    if (baseSessionId === 'laptop-volundr-local') {
      return [`${terminalId} $ `].join('\r\n');
    }
    return '$ ';
  }

  function ensureBuffer(sessionId: string): string {
    const existing = buffers.get(sessionId);
    if (existing !== undefined) return existing;
    const seeded = buildTranscript(sessionId);
    buffers.set(sessionId, seeded);
    return seeded;
  }

  return {
    subscribe: (sessionId, onData) => {
      const existing = subscribers.get(sessionId) ?? [];
      existing.push(onData);
      subscribers.set(sessionId, existing);
      setTimeout(() => {
        notify(sessionId, ensureBuffer(sessionId));
      }, 50);
      return () => {
        const updated = (subscribers.get(sessionId) ?? []).filter((cb) => cb !== onData);
        subscribers.set(sessionId, updated);
      };
    },
    send: (sessionId, data) => {
      if (data === '\r') {
        const chunk = '\r\nmock-output\r\n$ ';
        const next = `${ensureBuffer(sessionId)}${chunk}`;
        buffers.set(sessionId, next);
        notify(sessionId, chunk);
        return;
      }
      const next = `${ensureBuffer(sessionId)}${data}`;
      buffers.set(sessionId, next);
      notify(sessionId, data);
    },
  };
}

// ---------------------------------------------------------------------------
// IFileSystemPort mock
// ---------------------------------------------------------------------------

const SEED_FILE_TREE: FileTreeNode[] = [
  {
    name: 'src',
    path: '/workspace/src',
    kind: 'directory',
    children: [
      { name: 'index.ts', path: '/workspace/src/index.ts', kind: 'file', size: 512 },
      { name: 'app.tsx', path: '/workspace/src/app.tsx', kind: 'file', size: 1_024 },
    ],
  },
  { name: 'package.json', path: '/workspace/package.json', kind: 'file', size: 800 },
  { name: 'README.md', path: '/workspace/README.md', kind: 'file', size: 2_048 },
  {
    name: 'env',
    path: '/mnt/secrets',
    kind: 'directory',
    mountName: 'api-secrets',
    isSecret: true,
    children: [
      {
        name: 'API_KEY',
        path: '/mnt/secrets/API_KEY',
        kind: 'file',
        isSecret: true,
        mountName: 'api-secrets',
      },
    ],
  },
];

const SEED_FILE_CONTENTS: Record<string, string> = {
  '/workspace/src/index.ts': `import { App } from './app';\n\nconst app = new App();\napp.listen(8080);\n`,
  '/workspace/src/app.tsx': `import React from 'react';\n\nexport function App() {\n  return <div>Hello from the dev pod!</div>;\n}\n`,
  '/workspace/package.json': `{\n  "name": "mock-project",\n  "version": "0.0.1",\n  "type": "module"\n}\n`,
  '/workspace/README.md': `# Mock project\n\nThis is a mock workspace generated by the Völundr mock adapter.\n`,
};

export function createMockFileSystemPort(): IFileSystemPort {
  let tree = structuredClone(SEED_FILE_TREE);
  const contents = { ...SEED_FILE_CONTENTS };

  function findNode(nodes: FileTreeNode[], target: string): FileTreeNode | null {
    for (const node of nodes) {
      if (node.path === target) return node;
      if (node.children) {
        const found = findNode(node.children, target);
        if (found) return found;
      }
    }
    return null;
  }

  function findParent(nodes: FileTreeNode[], target: string): FileTreeNode | null {
    for (const node of nodes) {
      if (node.children?.some((child) => child.path === target)) return node;
      if (node.children) {
        const found = findParent(node.children, target);
        if (found) return found;
      }
    }
    return null;
  }

  function removePath(target: string) {
    const parent = findParent(tree, target);
    if (parent?.children) {
      parent.children = parent.children.filter((child) => child.path !== target);
      return;
    }
    tree = tree.filter((node) => node.path !== target);
  }

  return {
    listTree: async (_sessionId) => tree,

    expandDirectory: async (_sessionId, path) => {
      return findNode(tree, path)?.children ?? [];
    },

    readFile: async (_sessionId, path) => {
      const content = contents[path];
      if (!content) throw new Error(`File not found: ${path}`);
      return content;
    },

    writeFile: async (_sessionId, path, content) => {
      contents[path] = content;
      const existing = findNode(tree, path);
      if (existing) {
        existing.size = content.length;
        return;
      }
      const parentPath = path.slice(0, path.lastIndexOf('/'));
      const parent = findNode(tree, parentPath);
      const newNode: FileTreeNode = {
        name: path.split('/').at(-1) ?? path,
        path,
        kind: 'file',
        size: content.length,
      };
      if (parent?.children) {
        parent.children = [...parent.children, newNode].sort((a, b) =>
          a.kind === b.kind ? a.name.localeCompare(b.name) : a.kind === 'directory' ? -1 : 1,
        );
      } else {
        tree = [...tree, newNode];
      }
    },

    deletePaths: async (_sessionId, paths) => {
      for (const path of paths) {
        delete contents[path];
        removePath(path);
      }
    },
  };
}

// ---------------------------------------------------------------------------
// IMetricsStream mock
// ---------------------------------------------------------------------------

export function createMockMetricsStream(): IMetricsStream {
  return {
    subscribe: (_sessionId, onMetrics) => {
      onMetrics({ timestamp: Date.now(), cpu: 0.4, memMi: 320, gpu: 0 });
      const interval = setInterval(
        () =>
          onMetrics({
            timestamp: Date.now(),
            cpu: Math.random(),
            memMi: 300 + Math.random() * 100,
            gpu: 0,
          }),
        2_000,
      );
      return () => clearInterval(interval);
    },
  };
}
