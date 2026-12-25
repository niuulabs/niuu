import { describe, expect, it } from 'vitest';
import type { ForgeAskItem } from '@niuulabs/domain';
import {
  forgeAnswerMessage,
  forgeAnswerReply,
  forgeAnswerRequestId,
  forgeAskReply,
  forgeAskSelectionsFromReply,
  forgeQuestionStatuses,
  optionAnswer,
  QUOTED_QUESTION_LIMIT,
} from './forgeQuestions';
import type { ChatMessage } from './types';

const QUESTION_ID = '0b9c6c2e-8c0e-4a39-9d8e-3f2f4f0d8a11';

function item(overrides: Partial<ForgeAskItem> = {}): ForgeAskItem {
  return {
    id: 'when',
    kind: 'question',
    text: 'When should it ship?',
    header: null,
    options: [],
    multiSelect: false,
    allowText: true,
    default: null,
    deadline: null,
    ...overrides,
  };
}

function notice(id: string, input: Record<string, unknown>): ChatMessage {
  return {
    id,
    role: 'assistant',
    content: String(input.title ?? ''),
    createdAt: new Date(0),
    parts: [{ type: 'tool_use', id, name: 'forge_notification', input }],
  };
}

function said(id: string, content: string): ChatMessage {
  return { id, role: 'user', content, createdAt: new Date(0) };
}

describe('forge question answers', () => {
  it('quotes the question it answers, on one line, with curly quotes', () => {
    expect(forgeAnswerMessage('Ship  the "beta"\ntoday?', '  Ship today ')).toBe(
      'Answer to the question: "Ship the “beta” today?" — Ship today',
    );
  });

  it('cuts a long question at a word with an ellipsis', () => {
    const question = `${'word '.repeat(60)}end`;
    const message = forgeAnswerMessage(question, 'Yes');
    const quoted = message.slice('Answer to the question: "'.length, message.indexOf('" —'));
    expect(quoted.endsWith('word…')).toBe(true);
    expect(quoted.length).toBeLessThanOrEqual(QUOTED_QUESTION_LIMIT + 1);
  });

  it('gives each question one request id', () => {
    expect(forgeAnswerRequestId(QUESTION_ID)).toBe(`answer-${QUESTION_ID}`);
  });

  it('answers with the chosen labels, without the recommendation marks', () => {
    expect(optionAnswer('Ship today (Recommended)')).toBe('Ship today');
    expect(optionAnswer('Wait (default) (recommended)')).toBe('Wait');
    const one = [item()];
    expect(forgeAskReply(one, { when: { options: ['Ship today (Recommended)'], text: '' } })).toBe(
      'Ship today',
    );
    expect(forgeAskReply(one, { when: { options: ['Ship today'], text: ' after lunch ' } })).toBe(
      'Ship today — after lunch',
    );
    expect(forgeAskReply(one, { when: { options: [], text: 'Tomorrow' } })).toBe('Tomorrow');
  });

  it('puts each item on its own line when there are several', () => {
    const items = [item(), item({ id: 'who', text: 'Who reviews it?', multiSelect: true })];
    expect(
      forgeAskReply(items, {
        when: { options: ['Wait a day'], text: '' },
        who: { options: ['Ana', 'Bo'], text: '' },
      }),
    ).toBe('When should it ship? Wait a day\nWho reviews it? Ana, Bo');
  });

  it('reads a question as answered, then resolved, withdrawn or replaced from later turns', () => {
    const asked = notice('t1', {
      notification_id: QUESTION_ID,
      kind: 'decision',
      title: 'Ship today?',
      question: true,
    });
    const answer = forgeAnswerMessage('Ship today?', 'Yes');
    const about = (action: string) =>
      notice(`t-${action}`, {
        notification_id: 'other',
        kind: 'info',
        title: 'About the question',
        about_question: { id: `question:host-a:${QUESTION_ID}`, action },
      });

    expect(forgeQuestionStatuses([asked]).get(QUESTION_ID)).toBeUndefined();
    expect(forgeQuestionStatuses([said('u0', answer), asked]).get(QUESTION_ID)).toBeUndefined();
    expect(forgeQuestionStatuses([asked, said('u1', answer)]).get(QUESTION_ID)).toEqual({
      answer: { content: answer },
    });
    expect(
      forgeQuestionStatuses([asked, said('u1', answer), about('resolved')]).get(QUESTION_ID),
    ).toEqual({ answer: { content: answer }, closure: 'resolved' });
    expect(forgeQuestionStatuses([asked, about('withdrawn')]).get(QUESTION_ID)).toEqual({
      closure: 'withdrawn',
    });
    expect(forgeQuestionStatuses([asked, about('replace')]).get(QUESTION_ID)).toEqual({
      closure: 'replaced',
    });
    expect(forgeQuestionStatuses([asked, about('remind')]).get(QUESTION_ID)).toBeUndefined();
    expect(forgeAnswerReply('Ship today?', answer)).toBe('Yes');
  });

  it('reads the chosen options back from a reply', () => {
    const one = [
      item({
        options: [
          { label: 'Ship today (Recommended)', description: null, recommended: true },
          { label: 'Wait', description: null, recommended: false },
        ],
      }),
    ];
    expect(forgeAskSelectionsFromReply(one, 'Ship today \u2014 after lunch')).toEqual({
      when: { options: ['Ship today (Recommended)'], text: '' },
    });
    const two = [
      item({ options: [{ label: 'Wait', description: null, recommended: false }] }),
      item({
        id: 'who',
        text: 'Who?',
        multiSelect: true,
        options: [
          { label: 'Ana', description: null, recommended: false },
          { label: 'Bo', description: null, recommended: false },
        ],
      }),
    ];
    expect(forgeAskSelectionsFromReply(two, 'When should it ship? Wait\nWho? Ana, Bo')).toEqual({
      when: { options: ['Wait'], text: '' },
      who: { options: ['Ana', 'Bo'], text: '' },
    });
    expect(forgeAskSelectionsFromReply(one, 'Something else')).toEqual({});
  });
});
