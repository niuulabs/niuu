import { useId, useState, type FormEvent } from 'react';
import { Check, Clock, Undo2, X } from 'lucide-react';
import type {
  ForgeAskDefault,
  ForgeAskItem,
  ForgeAskOption,
  ForgeNotificationPayload,
} from '@niuulabs/domain';
import {
  forgeAnswerMessage,
  forgeAnswerReply,
  forgeAskReply,
  forgeAskSelectionsFromReply,
  optionAnswer,
  useForgeQuestions,
  type ForgeAskSelection,
  type ForgeQuestionStatus,
} from '../../forgeQuestions';
import './NotificationAnswer.css';

/** An action item is answered by reporting it done. */
const ACTION_OPTIONS: ForgeAskOption[] = [{ label: 'Done', description: null, recommended: false }];

/** The items a question notice asks: its `ask`, or the title itself, answered in words. */
function askItems(notification: ForgeNotificationPayload): ForgeAskItem[] {
  if (notification.ask?.items.length) return notification.ask.items;
  return [
    {
      id: 'reply',
      kind: 'question',
      text: notification.title,
      header: null,
      options: [],
      multiSelect: false,
      allowText: true,
      default: null,
      deadline: null,
    },
  ];
}

function itemOptions(item: ForgeAskItem): ForgeAskOption[] {
  return item.kind === 'action' && item.options.length === 0 ? ACTION_OPTIONS : item.options;
}

const DURATION_UNITS: Array<[RegExp, string]> = [
  [/(\d+)W/, 'w'],
  [/(\d+)D/, 'd'],
  [/T.*?(\d+)H/, 'h'],
  [/T.*?(\d+)M/, 'm'],
  [/T.*?(\d+(?:\.\d+)?)S/, 's'],
];

/** "after 4h", "after 1d 12h", or "at <local time>" for `default.after` / a deadline. */
export function formatWhen(value: string): string {
  if (value.startsWith('P')) {
    const parts = DURATION_UNITS.map(([pattern, unit]) => {
      const match = value.match(pattern);
      return match ? `${match[1]}${unit}` : null;
    }).filter(Boolean);
    return parts.length ? `after ${parts.join(' ')}` : `after ${value}`;
  }
  const at = new Date(value);
  return Number.isNaN(at.getTime())
    ? value
    : `at ${at.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })}`;
}

function defaultLine(fallback: ForgeAskDefault): string {
  const choice = fallback.option === 'none' ? 'nothing is chosen' : optionAnswer(fallback.option);
  return `If unanswered: ${choice}, ${formatWhen(fallback.after)}`;
}

const CLOSED_COPY = {
  resolved: 'Resolved',
  withdrawn: 'Withdrawn: the agent no longer needs an answer',
  replaced: 'Replaced by a newer question',
} as const;

function StatusLine({ status, live }: { status: ForgeQuestionStatus; live: boolean }) {
  const { closure, answer } = status;
  let icon = <Clock aria-hidden="true" />;
  let copy: string | null = null;
  if (closure === 'resolved') {
    icon = <Check aria-hidden="true" />;
    copy = CLOSED_COPY.resolved;
  } else if (closure) {
    icon = closure === 'withdrawn' ? <X aria-hidden="true" /> : <Undo2 aria-hidden="true" />;
    copy = CLOSED_COPY[closure];
  } else if (answer?.delivery === 'sending') {
    copy = 'Sending your answer…';
  } else if (answer?.delivery === 'pending') {
    copy = 'Answered. Forge is still delivering it to the session.';
  } else if (answer) {
    icon = <Check aria-hidden="true" />;
    copy = 'Answered, waiting for the session to confirm';
  } else if (!live) {
    copy = 'Open the live session to answer.';
  }
  if (!copy) return null;
  return (
    <div className="niuu-notice-ask__status" role="status" data-closure={closure}>
      {icon}
      <span>{copy}</span>
    </div>
  );
}

/**
 * The answer to a question notice, on its card: each item's choices (the recommended one
 * marked), a typed answer where the item allows one, and Submit. Read-only once answered,
 * resolved, withdrawn or replaced, and where the conversation cannot be answered in.
 */
export function NotificationAnswer({ notification }: { notification: ForgeNotificationPayload }) {
  const questions = useForgeQuestions();
  const baseId = useId();
  const items = askItems(notification);
  const [selections, setSelections] = useState<Record<string, ForgeAskSelection>>({});
  const notificationId = notification.notificationId!;
  const status = questions.statusOf(notificationId);
  const live = Boolean(questions.answer);
  const readOnly = !live || Boolean(status.closure) || Boolean(status.answer);

  // Answered before this card was shown (another tab, a reload): mark what the answer chose.
  const shown =
    status.answer && Object.keys(selections).length === 0
      ? forgeAskSelectionsFromReply(
          items,
          forgeAnswerReply(notification.title, status.answer.content),
        )
      : selections;
  const selection = (item: ForgeAskItem) => shown[item.id] ?? { options: [], text: '' };
  const update = (item: ForgeAskItem, next: Partial<ForgeAskSelection>) =>
    setSelections((previous) => ({ ...previous, [item.id]: { ...selection(item), ...next } }));

  const choose = (item: ForgeAskItem, label: string) => {
    const chosen = selection(item).options;
    if (item.multiSelect) {
      update(item, {
        options: chosen.includes(label)
          ? chosen.filter((value) => value !== label)
          : [...chosen, label],
      });
    } else {
      update(item, { options: chosen.includes(label) ? [] : [label] });
    }
  };

  const complete = items.every((item) => {
    const current = selection(item);
    return current.options.length > 0 || (item.allowText && current.text.trim().length > 0);
  });

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (readOnly || !complete) return;
    const reply = forgeAskReply(items, selections);
    questions.answer?.(notificationId, forgeAnswerMessage(notification.title, reply));
  };

  return (
    <form
      className="niuu-notice-ask"
      aria-label="Answer the question"
      data-readonly={readOnly || undefined}
      onSubmit={submit}
    >
      <fieldset className="niuu-notice-ask__fieldset" disabled={readOnly}>
        {items.map((item, itemIndex) => {
          const promptId = `${baseId}-${itemIndex}`;
          const options = itemOptions(item);
          const current = selection(item);
          const repeatsTitle = items.length === 1 && item.text === notification.title;
          return (
            <div
              key={item.id}
              className="niuu-notice-ask__item"
              role="group"
              aria-labelledby={promptId}
            >
              {item.header && <span className="niuu-notice-ask__header">{item.header}</span>}
              <p
                id={promptId}
                className={repeatsTitle ? 'niuu-notice-ask__sr-only' : 'niuu-notice-ask__text'}
              >
                {item.text}
              </p>
              {item.multiSelect && (
                <small className="niuu-notice-ask__hint">Select all that apply.</small>
              )}
              {options.length > 0 && (
                <div className="niuu-notice-ask__options">
                  {options.map((option, optionIndex) => {
                    const label = option.recommended ? optionAnswer(option.label) : option.label;
                    const descriptionId = `${promptId}-${optionIndex}`;
                    return (
                      <button
                        key={option.label}
                        type="button"
                        className="niuu-notice-ask__option"
                        data-multi={item.multiSelect || undefined}
                        data-recommended={option.recommended || undefined}
                        aria-label={option.recommended ? `${label} (recommended)` : label}
                        aria-describedby={option.description ? descriptionId : undefined}
                        aria-pressed={current.options.includes(option.label)}
                        onClick={() => choose(item, option.label)}
                      >
                        <span className="niuu-notice-ask__mark" aria-hidden="true" />
                        <span className="niuu-notice-ask__option-copy">
                          <span className="niuu-notice-ask__option-label">
                            {label}
                            {option.recommended && (
                              <span className="niuu-notice-ask__rec" aria-hidden="true">
                                Recommended
                              </span>
                            )}
                          </span>
                          {option.description && (
                            <small id={descriptionId} className="niuu-notice-ask__option-desc">
                              {option.description}
                            </small>
                          )}
                        </span>
                      </button>
                    );
                  })}
                </div>
              )}
              {item.allowText && !readOnly && (
                <input
                  className="niuu-notice-ask__input"
                  aria-label={options.length ? `Add to your answer: ${item.text}` : item.text}
                  placeholder={options.length ? 'Add a note (optional)' : 'Type your answer'}
                  value={current.text}
                  onChange={(event) => update(item, { text: event.target.value })}
                />
              )}
              {(item.default || item.deadline) && (
                <small className="niuu-notice-ask__meta">
                  {[
                    item.deadline ? `Needed ${formatWhen(item.deadline)}` : null,
                    item.default ? defaultLine(item.default) : null,
                  ]
                    .filter(Boolean)
                    .join(' · ')}
                </small>
              )}
            </div>
          );
        })}
      </fieldset>
      <StatusLine status={status} live={live} />
      {status.answer && (
        <p className="niuu-notice-ask__answer">
          <span className="niuu-notice-ask__answer-label">Your answer</span>
          <span data-testid="notice-answer">
            {forgeAnswerReply(notification.title, status.answer.content)}
          </span>
        </p>
      )}
      {status.error && (
        <p className="niuu-notice-ask__error" role="alert">
          {status.error}
        </p>
      )}
      {!readOnly && (
        <div className="niuu-notice-ask__foot">
          <button type="submit" className="niuu-notice-ask__submit" disabled={!complete}>
            Submit
          </button>
        </div>
      )}
    </form>
  );
}
