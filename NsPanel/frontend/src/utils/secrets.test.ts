import { describe, expect, it } from 'vitest';
import { generatePassword } from './secrets';

describe('generatePassword', () => {
  it('always has every character class the stricter tools require', () => {
    for (let i = 0; i < 500; i++) {
      const pw = generatePassword();
      expect(pw).toHaveLength(24);
      // Only what core/validators.py accepts.
      expect(pw).toMatch(/^[A-Za-z0-9_]+$/);
      expect(pw).toMatch(/[A-Z]/);
      expect(pw).toMatch(/[a-z]/);
      expect(pw).toMatch(/[0-9]/);
      expect(pw).toMatch(/_/);
    }
  });

  it('honours the requested length', () => {
    expect(generatePassword(40)).toHaveLength(40);
    expect(generatePassword(4)).toMatch(/^[A-Za-z0-9_]{4}$/);
  });

  it('does not repeat', () => {
    expect(generatePassword()).not.toBe(generatePassword());
  });
});
