/**
 * Forge session notifications — the value types shared by the inline chat card
 * (`@niuulabs/ui`) and the Forge notifications feed (`@niuulabs/plugin-volundr`).
 *
 * Mirrors the backend contract in `src/niuu/domain/notifications.py` and
 * `docs/forge/session-notifications-contract.md` §1. The parser is tolerant:
 * transcripts outlive releases, so an unknown kind or severity degrades to a
 * neutral value instead of hiding the notification.
 */

export const FORGE_NOTIFICATION_KINDS = [
  'milestone',
  'decision',
  'attention',
  'reply_ready',
  'error',
  'info',
] as const;
export type ForgeNotificationKind = (typeof FORGE_NOTIFICATION_KINDS)[number];

/** Ordered from least to most urgent; `severityRank` relies on this order. */
export const FORGE_NOTIFICATION_SEVERITIES = ['info', 'success', 'warning', 'critical'] as const;
export type ForgeNotificationSeverity = (typeof FORGE_NOTIFICATION_SEVERITIES)[number];

export const FORGE_NOTIFICATION_SOURCES = ['agent', 'system', 'operator'] as const;
export type ForgeNotificationSource = (typeof FORGE_NOTIFICATION_SOURCES)[number];

export const FORGE_NOTIFICATION_LINK_KINDS = ['url', 'file', 'pr', 'session', 'artifact'] as const;
export type ForgeNotificationLinkKind = (typeof FORGE_NOTIFICATION_LINK_KINDS)[number];

/** Tool part name of the notification turn the broker appends to the session log. */
/** How soon a speak intent should be said (backend `SpeakPriority`). */
export const FORGE_NOTIFICATION_SPEAK_PRIORITIES = ['now', 'next_window'] as const;
export type ForgeNotificationSpeakPriority = (typeof FORGE_NOTIFICATION_SPEAK_PRIORITIES)[number];

export const FORGE_NOTIFICATION_TOOL_NAME = 'forge_notification';

export interface ForgeNotificationLink {
  label: string;
  url: string | null;
  kind: ForgeNotificationLinkKind;
  fileId: string | null;
}

/**
 * What a voice client may say aloud for a notification, and how soon. Forge only
 * stores it; the phone decides whether and when to speak.
 */
export interface ForgeNotificationSpeak {
  text: string;
  priority: ForgeNotificationSpeakPriority;
}

/** The `tool_use` input of a `forge_notification` part (contract §1). */
export interface ForgeNotificationPayload {
  notificationId: string | null;
  kind: ForgeNotificationKind;
  severity: ForgeNotificationSeverity;
  title: string;
  body: string;
  links: ForgeNotificationLink[];
  correlationId: string | null;
  /** The notice is a question to the person (contract §12). */
  question?: boolean;
  /** The earlier question this notice refers to, and what it does to it. */
  aboutQuestion?: ForgeNotificationAboutQuestion;
  /** The question's structured items, when the agent gave any. */
  ask?: ForgeNotificationAsk;
}

/** What a notice does to an earlier question (`about_question.action`). */
export const FORGE_QUESTION_ACTIONS = [
  'remind',
  'replace',
  'relay',
  'resolved',
  'withdrawn',
] as const;
export type ForgeQuestionAction = (typeof FORGE_QUESTION_ACTIONS)[number];

/** `about_question`: the question reference (`question:<host>:<notification id>`) and the action. */
export interface ForgeNotificationAboutQuestion {
  id: string;
  action: ForgeQuestionAction;
}

/** One choice of an ask item. */
export interface ForgeAskOption {
  label: string;
  description: string | null;
  /** The asking agent recommends it (`recommended: true`, or an older `… (Recommended)` label). */
  recommended: boolean;
}

/** What happens if the person does not answer, and when (`option` may be `none`). */
export interface ForgeAskDefault {
  option: string;
  /** An ISO-8601 timestamp, or a duration from the notification (`PT4H`). */
  after: string;
}

/** An answerable question, or an action the person reports done. */
export interface ForgeAskItem {
  id: string;
  kind: 'question' | 'action';
  text: string;
  header: string | null;
  options: ForgeAskOption[];
  /** Several options may be chosen (questions only; default false). */
  multiSelect: boolean;
  /** A typed answer is accepted (default true). */
  allowText: boolean;
  default: ForgeAskDefault | null;
  deadline: string | null;
}

export interface ForgeNotificationAsk {
  items: ForgeAskItem[];
}

/** The label suffix older producers used to mark a recommendation. */
const RECOMMENDED_SUFFIX = '(recommended)';

function parseAskOption(value: unknown): ForgeAskOption | null {
  if (!value || typeof value !== 'object') return null;
  const raw = value as Record<string, unknown>;
  const label = typeof raw.label === 'string' ? raw.label.trim() : '';
  if (!label) return null;
  return {
    label,
    description: optionalString(raw.description),
    recommended: raw.recommended === true || label.toLowerCase().endsWith(RECOMMENDED_SUFFIX),
  };
}

function parseAskItem(value: unknown): ForgeAskItem | null {
  if (!value || typeof value !== 'object') return null;
  const raw = value as Record<string, unknown>;
  const id = optionalString(raw.id);
  const text = typeof raw.text === 'string' ? raw.text.trim() : '';
  const kind = raw.kind === 'action' ? 'action' : raw.kind === 'question' ? 'question' : null;
  if (!id || !text || !kind) return null;
  const options = Array.isArray(raw.options)
    ? raw.options.map(parseAskOption).filter((option): option is ForgeAskOption => !!option)
    : [];
  const fallback =
    raw.default && typeof raw.default === 'object'
      ? (raw.default as Record<string, unknown>)
      : null;
  const defaultOption = optionalString(fallback?.option);
  const defaultAfter = optionalString(fallback?.after);
  return {
    id,
    kind,
    text,
    header: optionalString(raw.header),
    options,
    multiSelect: kind === 'question' && raw.multi_select === true,
    // A question with no options can only be answered in words.
    allowText: raw.allow_text !== false || (kind === 'question' && options.length === 0),
    default: defaultOption && defaultAfter ? { option: defaultOption, after: defaultAfter } : null,
    deadline: optionalString(raw.deadline),
  };
}

/** A notice's `ask`, or `null` when it has no item a person could answer. */
export function parseForgeNotificationAsk(value: unknown): ForgeNotificationAsk | null {
  if (!value || typeof value !== 'object') return null;
  const items = (value as Record<string, unknown>).items;
  if (!Array.isArray(items)) return null;
  const parsed = items.map(parseAskItem).filter((item): item is ForgeAskItem => !!item);
  return parsed.length ? { items: parsed } : null;
}

/** A notice's `about_question`, or `null` when it has none (or it is malformed). */
export function parseForgeAboutQuestion(value: unknown): ForgeNotificationAboutQuestion | null {
  if (!value || typeof value !== 'object') return null;
  const raw = value as Record<string, unknown>;
  const id = optionalString(raw.id);
  if (!id || !includes(FORGE_QUESTION_ACTIONS, raw.action)) return null;
  return { id, action: raw.action as ForgeQuestionAction };
}

/** The notification id a question reference names (`question:<host>:<notification id>`). */
export function questionReferenceNotificationId(reference: string): string | null {
  if (!reference.startsWith('question:')) return null;
  const id = reference.slice(reference.lastIndexOf(':') + 1);
  return id || null;
}

function oneOf<T extends string>(values: readonly T[], value: unknown, fallback: T): T {
  return includes(values, value) ? (value as T) : fallback;
}

function optionalString(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value : null;
}

function includes(values: readonly string[], value: unknown): boolean {
  return typeof value === 'string' && values.includes(value);
}

export function isForgeNotificationKind(value: unknown): value is ForgeNotificationKind {
  return includes(FORGE_NOTIFICATION_KINDS, value);
}

export function isForgeNotificationSeverity(value: unknown): value is ForgeNotificationSeverity {
  return includes(FORGE_NOTIFICATION_SEVERITIES, value);
}

export function isForgeNotificationSource(value: unknown): value is ForgeNotificationSource {
  return includes(FORGE_NOTIFICATION_SOURCES, value);
}

/** Comparable rank; unknown values rank lowest, like the backend's `severity_rank`. */
export function severityRank(severity: string | null | undefined): number {
  const index = (FORGE_NOTIFICATION_SEVERITIES as readonly string[]).indexOf(severity ?? '');
  return index < 0 ? 0 : index;
}

/** A notification's speak intent, or `null` when it has none (or it is malformed). */
export function parseForgeNotificationSpeak(value: unknown): ForgeNotificationSpeak | null {
  if (!value || typeof value !== 'object') return null;
  const raw = value as Record<string, unknown>;
  const text = typeof raw.text === 'string' ? raw.text.trim() : '';
  if (!text) return null;
  return { text, priority: oneOf(FORGE_NOTIFICATION_SPEAK_PRIORITIES, raw.priority, 'now') };
}

export function parseForgeNotificationLinks(value: unknown): ForgeNotificationLink[] {
  if (!Array.isArray(value)) return [];
  const links: ForgeNotificationLink[] = [];
  for (const raw of value) {
    if (!raw || typeof raw !== 'object') continue;
    const link = raw as Record<string, unknown>;
    const label = optionalString(link.label);
    const url = optionalString(link.url);
    const fileId = optionalString(link.file_id ?? link.fileId);
    if (!label || (!url && !fileId)) continue;
    links.push({
      label,
      url,
      kind: oneOf(FORGE_NOTIFICATION_LINK_KINDS, link.kind, fileId ? 'file' : 'url'),
      fileId,
    });
  }
  return links;
}

/**
 * Read a notification from a turn part input (or a metadata copy of it).
 * Returns `null` only when there is nothing to show (no title).
 */
export function parseForgeNotificationPayload(input: unknown): ForgeNotificationPayload | null {
  if (!input || typeof input !== 'object') return null;
  const raw = input as Record<string, unknown>;
  const title = typeof raw.title === 'string' ? raw.title.trim() : '';
  if (!title) return null;
  return {
    notificationId: optionalString(raw.notification_id ?? raw.notificationId),
    kind: oneOf(FORGE_NOTIFICATION_KINDS, raw.kind, 'info'),
    severity: oneOf(FORGE_NOTIFICATION_SEVERITIES, raw.severity, 'info'),
    title,
    body: typeof raw.body === 'string' ? raw.body : '',
    links: parseForgeNotificationLinks(raw.links),
    correlationId: optionalString(raw.correlation_id ?? raw.correlationId),
    ...questionSignals(raw),
  };
}

function questionSignals(
  raw: Record<string, unknown>,
): Pick<ForgeNotificationPayload, 'question' | 'aboutQuestion' | 'ask'> {
  const out: Pick<ForgeNotificationPayload, 'question' | 'aboutQuestion' | 'ask'> = {};
  if (raw.question === true) out.question = true;
  const about = parseForgeAboutQuestion(raw.about_question ?? raw.aboutQuestion);
  if (about) out.aboutQuestion = about;
  const ask = parseForgeNotificationAsk(raw.ask);
  if (ask) out.ask = ask;
  return out;
}

const NOTIFY_CALL_NAMES = new Set([
  'mcp__forge__notify',
  'mcp__forge__forge_notify',
  'forge.notify',
  'forge.forge_notify',
  'forge__notify',
  'forge:notify',
  'forge/notify',
  'forge_notify',
]);

/**
 * Whether a raw tool call is the model's Forge MCP `notify` call that produced a
 * notification card. Claude names MCP tools `mcp__<server>__<tool>`; Codex MCP
 * calls are transcribed as `forge.notify` or, by older brokers, as the bare tool
 * name — the bare `notify` only counts when its input is a notification draft.
 */
export function isForgeNotifyCall(name: string, input?: Record<string, unknown> | null): boolean {
  const normalized = name.trim().toLowerCase();
  if (NOTIFY_CALL_NAMES.has(normalized)) return true;
  if (normalized !== 'notify' || !input) return false;
  return isForgeNotificationKind(input.kind) && typeof input.title === 'string';
}
