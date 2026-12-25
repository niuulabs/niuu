import { describe, expect, it } from 'vitest';
import {
  isForgeNotificationKind,
  isForgeNotificationSeverity,
  isForgeNotificationSource,
  isForgeNotifyCall,
  parseForgeNotificationLinks,
  parseForgeNotificationPayload,
  parseForgeNotificationSpeak,
  questionReferenceNotificationId,
  severityRank,
} from './forge-notification';

describe('forge notification value types', () => {
  it('parses the broker turn input into a payload', () => {
    expect(
      parseForgeNotificationPayload({
        notification_id: 'n-1',
        kind: 'milestone',
        severity: 'success',
        title: '  Migration done ',
        body: 'All **green**',
        links: [
          { label: 'PR', url: 'https://example.test/pr/1', kind: 'pr', file_id: null },
          { label: 'Report', file_id: 'f_abc', kind: 'file' },
        ],
        correlation_id: 'corr',
      }),
    ).toEqual({
      notificationId: 'n-1',
      kind: 'milestone',
      severity: 'success',
      title: 'Migration done',
      body: 'All **green**',
      links: [
        { label: 'PR', url: 'https://example.test/pr/1', kind: 'pr', fileId: null },
        { label: 'Report', url: null, kind: 'file', fileId: 'f_abc' },
      ],
      correlationId: 'corr',
    });
  });

  it('degrades unknown kinds, severities and link kinds instead of hiding the card', () => {
    const payload = parseForgeNotificationPayload({
      kind: 'party',
      severity: 'apocalyptic',
      title: 'Hello',
      links: [{ label: 'Artifact', fileId: 'f1', kind: 'mystery' }],
    });
    expect(payload).toMatchObject({
      kind: 'info',
      severity: 'info',
      body: '',
      notificationId: null,
      correlationId: null,
      links: [{ label: 'Artifact', url: null, kind: 'file', fileId: 'f1' }],
    });
  });

  it('returns null when there is no title to show', () => {
    expect(parseForgeNotificationPayload(null)).toBeNull();
    expect(parseForgeNotificationPayload('title')).toBeNull();
    expect(parseForgeNotificationPayload({ kind: 'info', title: '   ' })).toBeNull();
  });

  it('parses a speak intent, defaulting the priority and refusing blank text', () => {
    expect(parseForgeNotificationSpeak({ text: ' Done. ', priority: 'next_window' })).toEqual({
      text: 'Done.',
      priority: 'next_window',
    });
    expect(parseForgeNotificationSpeak({ text: 'Done.' })).toEqual({
      text: 'Done.',
      priority: 'now',
    });
    expect(parseForgeNotificationSpeak({ text: ' ' })).toBeNull();
    expect(parseForgeNotificationSpeak({ text: 3 })).toBeNull();
    expect(parseForgeNotificationSpeak('Done.')).toBeNull();
    expect(parseForgeNotificationSpeak(null)).toBeNull();
  });

  it('drops malformed links', () => {
    expect(parseForgeNotificationLinks('nope')).toEqual([]);
    expect(
      parseForgeNotificationLinks([
        null,
        'x',
        { url: 'https://no-label.test' },
        { label: 'no target' },
        { label: 'ok', url: 'https://ok.test' },
      ]),
    ).toEqual([{ label: 'ok', url: 'https://ok.test', kind: 'url', fileId: null }]);
  });

  it('ranks severities like the backend and ranks unknown values lowest', () => {
    expect(severityRank('info')).toBe(0);
    expect(severityRank('success')).toBe(1);
    expect(severityRank('warning')).toBe(2);
    expect(severityRank('critical')).toBe(3);
    expect(severityRank('loud')).toBe(0);
    expect(severityRank(undefined)).toBe(0);
  });

  it('guards kind, severity and source values', () => {
    expect(isForgeNotificationKind('reply_ready')).toBe(true);
    expect(isForgeNotificationKind('nope')).toBe(false);
    expect(isForgeNotificationKind(3)).toBe(false);
    expect(isForgeNotificationSeverity('critical')).toBe(true);
    expect(isForgeNotificationSeverity('fatal')).toBe(false);
    expect(isForgeNotificationSource('operator')).toBe(true);
    expect(isForgeNotificationSource('robot')).toBe(false);
  });

  it('recognises the Forge MCP notify call for Claude and Codex transcripts', () => {
    expect(isForgeNotifyCall('mcp__forge__notify')).toBe(true);
    expect(isForgeNotifyCall('MCP__forge__notify')).toBe(true);
    expect(isForgeNotifyCall('forge.notify')).toBe(true);
    expect(isForgeNotifyCall('mcp__forge__forge_notify')).toBe(true);
    expect(isForgeNotifyCall('notify', { kind: 'milestone', title: 'x' })).toBe(true);
    expect(isForgeNotifyCall('notify', { kind: 'slack', title: 'x' })).toBe(false);
    expect(isForgeNotifyCall('notify')).toBe(false);
    expect(isForgeNotifyCall('mcp__other__notify')).toBe(false);
    expect(isForgeNotifyCall('Bash', { kind: 'info', title: 'x' })).toBe(false);
  });

  it('reads a question notice and its ask, with the client defaults for omitted flags', () => {
    const payload = parseForgeNotificationPayload({
      notification_id: 'n-q',
      kind: 'decision',
      severity: 'info',
      title: 'Ship today or wait?',
      question: true,
      ask: {
        items: [
          {
            id: 'when',
            kind: 'question',
            text: 'When should it ship?',
            header: 'Release',
            options: [
              { label: 'Ship today', description: 'Low risk.', recommended: true },
              { label: 'Wait a day' },
              { label: 'Split it (Recommended)' },
              { label: '  ' },
            ],
            default: { option: 'Wait a day', after: 'PT4H' },
          },
          { id: 'tag', kind: 'action', text: 'Tag the release when it is out.' },
          { id: 'why', kind: 'question', text: 'Anything else?', allow_text: false },
          { id: '', kind: 'question', text: 'No id' },
          { id: 'odd', kind: 'command', text: 'Not a kind' },
        ],
      },
    });
    expect(payload?.question).toBe(true);
    expect(payload?.ask?.items).toEqual([
      {
        id: 'when',
        kind: 'question',
        text: 'When should it ship?',
        header: 'Release',
        options: [
          { label: 'Ship today', description: 'Low risk.', recommended: true },
          { label: 'Wait a day', description: null, recommended: false },
          { label: 'Split it (Recommended)', description: null, recommended: true },
        ],
        multiSelect: false,
        allowText: true,
        default: { option: 'Wait a day', after: 'PT4H' },
        deadline: null,
      },
      {
        id: 'tag',
        kind: 'action',
        text: 'Tag the release when it is out.',
        header: null,
        options: [],
        multiSelect: false,
        allowText: true,
        default: null,
        deadline: null,
      },
      {
        id: 'why',
        kind: 'question',
        text: 'Anything else?',
        header: null,
        options: [],
        multiSelect: false,
        // A question without options can only be answered in words.
        allowText: true,
        default: null,
        deadline: null,
      },
    ]);
  });

  it('reads about_question and leaves the question signals out when absent or malformed', () => {
    const about = parseForgeNotificationPayload({
      title: 'Answered',
      about_question: {
        id: 'question:host-a:0b9c6c2e-8c0e-4a39-9d8e-3f2f4f0d8a11',
        action: 'resolved',
      },
    });
    expect(about?.aboutQuestion).toEqual({
      id: 'question:host-a:0b9c6c2e-8c0e-4a39-9d8e-3f2f4f0d8a11',
      action: 'resolved',
    });
    const plain = parseForgeNotificationPayload({
      title: 'Plain',
      question: 'yes',
      about_question: { id: 'q', action: 'explode' },
      ask: { items: [] },
    });
    expect(plain).not.toHaveProperty('question');
    expect(plain).not.toHaveProperty('aboutQuestion');
    expect(plain).not.toHaveProperty('ask');
  });

  it('takes the notification id out of a question reference', () => {
    expect(
      questionReferenceNotificationId('question:host-a:0b9c6c2e-8c0e-4a39-9d8e-3f2f4f0d8a11'),
    ).toBe('0b9c6c2e-8c0e-4a39-9d8e-3f2f4f0d8a11');
    expect(questionReferenceNotificationId('notice:abc')).toBeNull();
  });
});
