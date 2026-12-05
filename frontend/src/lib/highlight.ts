// Highlighting a cited chunk on the rendered PDF page.
//
// pdf.js renders a page's text as many small runs (often one per line). A run
// is highlighted when its text occurs inside the cited chunk. Matching is on
// normalised text so ligatures, quotes, dashes and line-break hyphenation in
// the PDF don't defeat it. Very short runs ("the", "1.") are never highlighted:
// they occur in almost any chunk and would light up the whole page.

const MIN_RUN_CHARS = 12;

export function normalize(text: string): string {
  return text
    .normalize('NFKC')
    .toLowerCase()
    .replace(/[‘’‛′]/g, "'")
    .replace(/[“”‟″]/g, '"')
    .replace(/[‐-―−]/g, '-')
    .replace(/-\s*\n\s*/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

export function makeMatcher(chunkText: string): (run: string) => boolean {
  const haystack = normalize(chunkText);
  return (run: string) => {
    const needle = normalize(run);
    return needle.length >= MIN_RUN_CHARS && haystack.includes(needle);
  };
}

export function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}
