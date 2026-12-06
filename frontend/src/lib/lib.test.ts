import { describe, expect, it } from 'vitest';

import { splitCitations } from './citations';
import { formatBytes, pageLabel, sectionPath } from './format';
import { escapeHtml, makeMatcher, normalize } from './highlight';

describe('splitCitations', () => {
  it('turns [n] into citations and keeps the surrounding text', () => {
    expect(splitCitations('Use MFA [1]. Rotate keys [2].', 2)).toEqual([
      { kind: 'text', text: 'Use MFA ' },
      { kind: 'cite', n: 1 },
      { kind: 'text', text: '. Rotate keys ' },
      { kind: 'cite', n: 2 },
      { kind: 'text', text: '.' },
    ]);
  });

  it('expands grouped citations', () => {
    const cites = splitCitations('Both [1, 3] and [2][3].', 3).flatMap((s) =>
      s.kind === 'cite' ? [s.n] : [],
    );
    expect(cites).toEqual([1, 3, 2, 3]);
  });

  it('leaves numbers that name no source as plain text', () => {
    expect(splitCitations('See [4] and [0].', 3)).toEqual([
      { kind: 'text', text: 'See [4] and [0].' },
    ]);
  });
});

describe('highlight matching', () => {
  const chunk =
    'Protect all forms of code from unauthorized access and tampering (PS.1).\n' +
    'Store all forms of code \u2014 including source code and executable code \u2014 based on ' +
    'the principle of least privilege.';
  const matches = makeMatcher(chunk);

  it('matches PDF text runs that occur in the cited chunk', () => {
    expect(matches('Protect all forms of code from unauthorized')).toBe(true);
    // Different dash and spacing in the PDF still match.
    expect(matches('Store all forms of code - including source')).toBe(true);
  });

  it('ignores runs that are not in the chunk, or too short to mean anything', () => {
    expect(matches('Respond to vulnerabilities')).toBe(false);
    expect(matches('code')).toBe(false);
  });

  it('normalises ligatures, quotes and hyphenation at line breaks', () => {
    expect(normalize('\uFB01le the \u201Cveri-\nfied\u201D')).toBe('file the "verified"');
  });

  it('escapes text before it is injected into the text layer', () => {
    expect(escapeHtml('<img src=x onerror="a">&')).toBe(
      '&lt;img src=x onerror=&quot;a&quot;&gt;&amp;',
    );
  });
});

describe('format', () => {
  it('formats sizes and page ranges', () => {
    expect(formatBytes(512)).toBe('512 B');
    expect(formatBytes(739_891)).toBe('723 KB');
    expect(formatBytes(5 * 1024 * 1024)).toBe('5.0 MB');
    expect(pageLabel(3, 3)).toBe('p. 3');
    expect(pageLabel(3, 4)).toBe('pp. 3\u20134');
  });
});

describe('sectionPath', () => {
  it('drops a leading heading that only repeats the document title', () => {
    const base = { document_title: 'Travel Policy', filename: 'travel.pdf' };
    expect(sectionPath({ ...base, heading_path: ['Travel Policy'] })).toEqual([]);
    expect(sectionPath({ ...base, heading_path: ['Travel Policy', '3. Meals'] })).toEqual([
      '3. Meals',
    ]);
    expect(sectionPath({ ...base, heading_path: ['3. Meals'] })).toEqual(['3. Meals']);
  });
});
