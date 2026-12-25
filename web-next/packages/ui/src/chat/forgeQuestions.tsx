import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from 'react';
import {
  FORGE_NOTIFICATION_TOOL_NAME,
  parseForgeNotificationPayload,
  questionReferenceNotificationId,
  type ForgeAskItem,
} from '@niuulabs/domain';
import type { ChatMessage } from './types';

/**
 * Questions an agent put to the person as a Forge notification (`notify` with `question` and
 * an `ask`, contract §12), answered on their card in the conversation.
 *
 * The answer is an ordinary message to the asking session (`POST /sessions/{id}/messages`)
 * with a stable `request_id`; delivery is not resolution. The asking session confirms it later
 * with a notice whose `about_question` names the question (`resolved`), or withdraws or
 * replaces it, and the card then shows that, read-only.
 */

/** How a later notice closed a question. */
export type ForgeQuestionClosure = 'resolved' | 'withdrawn' | 'replaced';

/** Where the answer from this view is. */
export type ForgeQuestionDelivery = 'sending' | 'delivered' | 'pending';

/** What the conversation knows about one question notice. */
export interface ForgeQuestionStatus {
  /** A later notice resolved, withdrew or replaced it. */
  closure?: ForgeQuestionClosure;
  /** The answer sent: from this view, or the person's message in the transcript. */
  answer?: { content: string; delivery?: ForgeQuestionDelivery };
  /** Why the last answer from this view was refused. */
  error?: string;
}

/** The request id of the answer to a question: one per question, so a retry is the same message. */
export function forgeAnswerRequestId(notificationId: string): string {
  return `answer-${notificationId}`;
}

/** The longest question an answer quotes, in characters. */
export const QUOTED_QUESTION_LIMIT = 200;

/**
 * What an answer sends to the session: `Answer to the question: "<question>" — <reply>`, so the
 * agent can tell which of its questions it answers. The question is one line, cut at a word
 * with "…" past {@link QUOTED_QUESTION_LIMIT}, its straight double quotes made curly. Other
 * Forge clients send the same words.
 */
export function forgeAnswerMessage(question: string, reply: string): string {
  let quoted = question.split(/\s+/).filter(Boolean).join(' ');
  if (quoted.length > QUOTED_QUESTION_LIMIT) {
    const cut = quoted.slice(0, QUOTED_QUESTION_LIMIT);
    const wholeWord = /\s/.test(quoted.charAt(QUOTED_QUESTION_LIMIT));
    const lastSpace = cut.search(/\s\S*$/);
    let atWord = wholeWord || lastSpace < 0 ? cut : cut.slice(0, lastSpace);
    while (/[\s\p{P}]$/u.test(atWord) && !atWord.endsWith('"')) atWord = atWord.slice(0, -1);
    quoted = `${atWord}…`;
  }
  let opening = true;
  quoted = quoted.replace(/"/g, () => {
    const mark = opening ? '“' : '”';
    opening = !opening;
    return mark;
  });
  const answer = reply.trim();
  return quoted ? `Answer to the question: "${quoted}" — ${answer}` : answer;
}

/** The start of every answer to a question with this title. */
function answerPrefix(question: string): string {
  return forgeAnswerMessage(question, '').trimEnd();
}

/** The person's reply in an answer message (the message without the question it quotes). */
export function forgeAnswerReply(question: string, content: string): string {
  const prefix = answerPrefix(question);
  return content.startsWith(prefix) ? content.slice(prefix.length).trim() : content;
}

const ANSWER_MARKS = ['(recommended)', '(recommendation)', '(default)'];

/** An option's label as an answer: the agent's recommendation marks are not the person's. */
export function optionAnswer(label: string): string {
  let words = label.trim();
  for (let changed = true; changed;) {
    changed = false;
    for (const mark of ANSWER_MARKS) {
      if (words.toLowerCase().endsWith(mark)) {
        words = words.slice(0, -mark.length).trim();
        changed = true;
      }
    }
  }
  return words || label.trim();
}

/** What the person chose and typed for one item. */
export interface ForgeAskSelection {
  options: string[];
  text: string;
}

/**
 * The reply for a notice's items: one item, its answer alone; several, each item's text with
 * its answer on a line. An answer is the chosen labels (", "), then " — " and any typed words.
 */
export function forgeAskReply(
  items: readonly ForgeAskItem[],
  selections: Readonly<Record<string, ForgeAskSelection>>,
): string {
  const lines = items.map((item) => {
    const selection = selections[item.id] ?? { options: [], text: '' };
    const chosen = selection.options.map(optionAnswer).join(', ');
    const free = selection.text.trim();
    const value = free ? (chosen ? `${chosen} — ${free}` : free) : chosen;
    return { text: item.text, value };
  });
  if (lines.length === 1) return lines[0]!.value;
  return lines.map((line) => `${line.text} ${line.value}`).join('\n');
}

/**
 * The options an answer chose, read back from its reply ({@link forgeAskReply}'s words), so a
 * card answered elsewhere or before a reload still marks them.
 */
export function forgeAskSelectionsFromReply(
  items: readonly ForgeAskItem[],
  reply: string,
): Record<string, ForgeAskSelection> {
  const lines = items.length === 1 ? [reply] : reply.split('\n');
  const selections: Record<string, ForgeAskSelection> = {};
  items.forEach((item, index) => {
    let value = lines[index] ?? '';
    if (items.length > 1) {
      if (!value.startsWith(`${item.text} `)) return;
      value = value.slice(item.text.length + 1);
    }
    const chosen = value.split(' \u2014 ')[0]!.split(', ');
    const options = (
      item.kind === 'action' && !item.options.length ? ['Done'] : item.options.map((o) => o.label)
    ).filter((label) => chosen.includes(optionAnswer(label)));
    if (options.length) selections[item.id] = { options, text: '' };
  });
  return selections;
}

const CLOSURES: Partial<Record<string, ForgeQuestionClosure>> = {
  resolved: 'resolved',
  withdrawn: 'withdrawn',
  replace: 'replaced',
};

/**
 * Each question notice's status from the conversation: closed by a later notice about it, or
 * answered by a later message of the person's that quotes it.
 */
export function forgeQuestionStatuses(
  messages: readonly ChatMessage[],
): ReadonlyMap<string, ForgeQuestionStatus> {
  const statuses = new Map<string, ForgeQuestionStatus>();
  const open: Array<{ id: string; prefix: string }> = [];
  for (const message of messages) {
    if (message.role === 'user') {
      const content = message.content.trim();
      for (const question of open) {
        if (statuses.get(question.id)?.answer) continue;
        if (content.startsWith(question.prefix)) {
          statuses.set(question.id, { ...statuses.get(question.id), answer: { content } });
        }
      }
      continue;
    }
    for (const part of message.parts ?? []) {
      if (part.type !== 'tool_use' || part.name !== FORGE_NOTIFICATION_TOOL_NAME) continue;
      const notice = parseForgeNotificationPayload(part.input);
      if (!notice) continue;
      if (notice.notificationId && (notice.question || notice.ask)) {
        open.push({ id: notice.notificationId, prefix: answerPrefix(notice.title) });
      }
      const about = notice.aboutQuestion;
      const closure = about ? CLOSURES[about.action] : undefined;
      const target = about ? questionReferenceNotificationId(about.id) : null;
      if (closure && target) statuses.set(target, { ...statuses.get(target), closure });
    }
  }
  return statuses;
}

/** Sends an answer; resolves with Forge's delivery, rejects with why it was refused. */
export type ForgeQuestionAnswerer = (answer: {
  notificationId: string;
  content: string;
  requestId: string;
}) => Promise<'delivered' | 'pending'>;

export interface ForgeQuestionsState {
  statusOf: (notificationId: string) => ForgeQuestionStatus;
  /** Answers a question. Absent where the conversation cannot be answered in (a replay). */
  answer?: (notificationId: string, content: string) => void;
}

const NO_STATUS: ForgeQuestionStatus = {};
const READ_ONLY: ForgeQuestionsState = { statusOf: () => NO_STATUS };

const ForgeQuestionsContext = createContext<ForgeQuestionsState>(READ_ONLY);

interface Sent {
  content: string;
  delivery?: ForgeQuestionDelivery;
  error?: string;
}

/** The question cards' state for one conversation, and how to answer them. */
export function ForgeQuestionsProvider({
  messages,
  onAnswer,
  children,
}: {
  messages: readonly ChatMessage[];
  onAnswer?: ForgeQuestionAnswerer;
  children: ReactNode;
}) {
  const transcript = useMemo(() => forgeQuestionStatuses(messages), [messages]);
  const [sent, setSent] = useState<ReadonlyMap<string, Sent>>(() => new Map());

  const record = useCallback((notificationId: string, entry: Sent) => {
    setSent((previous) => new Map(previous).set(notificationId, entry));
  }, []);

  const answer = useCallback(
    (notificationId: string, content: string) => {
      if (!onAnswer) return;
      record(notificationId, { content, delivery: 'sending' });
      onAnswer({ notificationId, content, requestId: forgeAnswerRequestId(notificationId) }).then(
        (delivery) => record(notificationId, { content, delivery }),
        (error: unknown) =>
          record(notificationId, {
            content,
            error: error instanceof Error ? error.message : String(error),
          }),
      );
    },
    [onAnswer, record],
  );

  const value = useMemo<ForgeQuestionsState>(
    () => ({
      statusOf: (notificationId) => {
        const known = transcript.get(notificationId) ?? NO_STATUS;
        const mine = sent.get(notificationId);
        if (!mine) return known;
        if (mine.error) return { ...known, error: mine.error };
        // The transcript's copy of the message is the answer; until it arrives, this view's.
        return {
          ...known,
          answer: known.answer ?? { content: mine.content, delivery: mine.delivery },
        };
      },
      ...(onAnswer ? { answer } : {}),
    }),
    [transcript, sent, onAnswer, answer],
  );

  return <ForgeQuestionsContext.Provider value={value}>{children}</ForgeQuestionsContext.Provider>;
}

export function useForgeQuestions(): ForgeQuestionsState {
  return useContext(ForgeQuestionsContext);
}
