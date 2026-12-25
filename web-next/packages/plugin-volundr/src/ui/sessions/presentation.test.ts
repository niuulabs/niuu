import { describe, expect, it } from 'vitest';
import { modelLabel } from '@niuulabs/domain';
import { sessionModelLabel } from './presentation';

describe('sessionModelLabel', () => {
  it('names a Claude session by its definition when it has no model', () => {
    expect(
      sessionModelLabel({
        model: '',
        sessionDefinition: 'skuldClaudeInteractive',
        origin: 'volundr',
      }),
    ).toBe('Claude');
  });

  it('names a Codex session by its definition when it has no model', () => {
    expect(
      sessionModelLabel({ model: '', sessionDefinition: 'skuldCodex', origin: 'volundr' }),
    ).toBe('Codex');
  });

  it('names nothing when neither model nor definition says which harness runs it', () => {
    expect(sessionModelLabel({ model: '', origin: 'volundr' })).toBeUndefined();
  });

  it('prefers the model when there is one', () => {
    expect(
      sessionModelLabel({
        model: 'gpt-6-astra',
        sessionDefinition: 'skuldCodex',
        origin: 'volundr',
      }),
    ).toBe(modelLabel('gpt-6-astra'));
  });
});
