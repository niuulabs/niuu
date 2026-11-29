import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { parseForgeNotificationPayload } from '@niuulabs/domain';
import { NotificationCard } from './NotificationCard';
import { formatWhen } from './NotificationAnswer';
import {
  ForgeQuestionsProvider,
  forgeAnswerMessage,
  type ForgeQuestionAnswerer,
} from '../../forgeQuestions';
import type { ChatMessage } from '../../types';

const QUESTION_ID = '0b9c6c2e-8c0e-4a39-9d8e-3f2f4f0d8a11';

const decisionInput = {
  notification_id: QUESTION_ID,
  kind: 'decision',
  severity: 'info',
  title: 'Which way should the release go?',
  body: 'It needs a choice before work continues.',
  question: true,
  ask: {
    items: [
      {
        id: 'release',
        kind: 'question',
        text: 'Which way should the release go?',
        options: [
          { label: 'Ship today', description: 'Low risk.', recommended: true },
          { label: 'Wait a day' },
        ],
        default: { option: 'Wait a day', after: 'PT4H' },
      },
    ],
  },
};

function turn(id: string, input: Record<string, unknown>): ChatMessage {
  return {
    id,
    role: 'assistant',
    content: String(input.title),
    createdAt: new Date(0),
    parts: [{ type: 'tool_use', id, name: 'forge_notification', input }],
  };
}

function renderCard(
  input: Record<string, unknown>,
  { messages, onAnswer }: { messages?: ChatMessage[]; onAnswer?: ForgeQuestionAnswerer } = {},
) {
  const notification = parseForgeNotificationPayload(input)!;
  return render(
    <ForgeQuestionsProvider messages={messages ?? [turn('t1', input)]} onAnswer={onAnswer}>
      <NotificationCard notification={notification} />
    </ForgeQuestionsProvider>,
  );
}

describe('NotificationAnswer', () => {
  it('shows a decision’s choices with the recommended one marked, and answers on Submit', async () => {
    const onAnswer = vi.fn<ForgeQuestionAnswerer>(async () => 'delivered');
    renderCard(decisionInput, { onAnswer });
    const form = screen.getByRole('form', { name: 'Answer the question' });
    const ship = within(form).getByRole('button', { name: 'Ship today (recommended)' });
    expect(ship).toHaveTextContent('Recommended');
    expect(within(form).getByText('Low risk.')).toBeInTheDocument();
    expect(within(form).getByText('If unanswered: Wait a day, after 4h')).toBeInTheDocument();

    const submit = within(form).getByRole('button', { name: 'Submit' });
    expect(submit).toBeDisabled();
    fireEvent.click(ship);
    expect(ship).toHaveAttribute('aria-pressed', 'true');
    fireEvent.change(within(form).getByRole('textbox'), { target: { value: 'before five' } });
    fireEvent.click(submit);

    expect(onAnswer).toHaveBeenCalledWith({
      notificationId: QUESTION_ID,
      content: forgeAnswerMessage(decisionInput.title, 'Ship today — before five'),
      requestId: `answer-${QUESTION_ID}`,
    });
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Answered, waiting for the session to confirm',
      ),
    );
    expect(screen.getByTestId('notice-answer')).toHaveTextContent('Ship today — before five');
    expect(screen.queryByRole('button', { name: 'Submit' })).toBeNull();
    expect(ship).toBeDisabled();
  });

  it('chooses one option, or several when the item allows it', () => {
    renderCard(
      {
        ...decisionInput,
        ask: {
          items: [
            {
              id: 'who',
              kind: 'question',
              text: 'Who reviews it?',
              multi_select: true,
              allow_text: false,
              options: [{ label: 'Ana' }, { label: 'Bo' }],
            },
          ],
        },
      },
      { onAnswer: vi.fn() },
    );
    const ana = screen.getByRole('button', { name: 'Ana' });
    const bo = screen.getByRole('button', { name: 'Bo' });
    fireEvent.click(ana);
    fireEvent.click(bo);
    expect(ana).toHaveAttribute('aria-pressed', 'true');
    expect(bo).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByText('Select all that apply.')).toBeInTheDocument();
    expect(screen.queryByRole('textbox')).toBeNull();
  });

  it('says what went wrong and lets the answer go again', async () => {
    const onAnswer = vi
      .fn<ForgeQuestionAnswerer>()
      .mockRejectedValueOnce(new Error('Forge didn’t take the answer: session is stopped'))
      .mockResolvedValueOnce('pending');
    renderCard(decisionInput, { onAnswer });
    fireEvent.click(screen.getByRole('button', { name: 'Wait a day' }));
    fireEvent.click(screen.getByRole('button', { name: 'Submit' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('session is stopped');
    fireEvent.click(screen.getByRole('button', { name: 'Submit' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Forge is still delivering it'),
    );
    expect(onAnswer.mock.calls[1]![0].requestId).toBe(onAnswer.mock.calls[0]![0].requestId);
  });

  it('shows a resolved, withdrawn or replaced question read-only', () => {
    for (const [action, copy] of [
      ['resolved', 'Resolved'],
      ['withdrawn', 'Withdrawn'],
      ['replace', 'Replaced by a newer question'],
    ] as const) {
      const { unmount } = renderCard(decisionInput, {
        onAnswer: vi.fn(),
        messages: [
          turn('t1', decisionInput),
          turn('t2', {
            notification_id: 'n-2',
            kind: 'info',
            title: 'Update',
            about_question: { id: `question:host-a:${QUESTION_ID}`, action },
          }),
        ],
      });
      const form = screen.getByRole('form', { name: 'Answer the question' });
      expect(within(form).getByRole('status')).toHaveTextContent(copy);
      expect(within(form).getByRole('button', { name: 'Wait a day' })).toBeDisabled();
      expect(within(form).queryByRole('button', { name: 'Submit' })).toBeNull();
      unmount();
    }
  });

  it('shows an answer already in the conversation, and is read-only where it cannot be answered', () => {
    const answer = forgeAnswerMessage(decisionInput.title, 'Wait a day');
    const { unmount } = renderCard(decisionInput, {
      onAnswer: vi.fn(),
      messages: [
        turn('t1', decisionInput),
        { id: 'u1', role: 'user', content: answer, createdAt: new Date(0) },
      ],
    });
    expect(screen.getByTestId('notice-answer')).toHaveTextContent('Wait a day');
    expect(screen.getByRole('button', { name: 'Wait a day' })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    expect(screen.queryByRole('button', { name: 'Submit' })).toBeNull();
    unmount();

    renderCard(decisionInput);
    expect(screen.getByRole('status')).toHaveTextContent('Open the live session to answer.');
    expect(screen.queryByRole('button', { name: 'Submit' })).toBeNull();
  });

  it('answers a question without an ask in words, and leaves other notices alone', () => {
    const onAnswer = vi.fn<ForgeQuestionAnswerer>(async () => 'delivered');
    const { unmount } = renderCard(
      {
        notification_id: QUESTION_ID,
        kind: 'decision',
        title: 'What should it be called?',
        question: true,
      },
      { onAnswer },
    );
    fireEvent.change(screen.getByRole('textbox', { name: 'What should it be called?' }), {
      target: { value: 'Northwind' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Submit' }));
    expect(onAnswer.mock.calls[0]![0].content).toBe(
      forgeAnswerMessage('What should it be called?', 'Northwind'),
    );
    unmount();

    renderCard({ notification_id: 'n-9', kind: 'milestone', title: 'Done' });
    expect(screen.queryByRole('form')).toBeNull();
  });

  it('says when a default or deadline applies', () => {
    expect(formatWhen('PT4H')).toBe('after 4h');
    expect(formatWhen('P1DT12H')).toBe('after 1d 12h');
    expect(formatWhen('PT30M')).toBe('after 30m');
    expect(formatWhen('2026-01-02T10:00:00Z')).toMatch(/^at /);
  });
});
