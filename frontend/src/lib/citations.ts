export type Segment = { kind: 'text'; text: string } | { kind: 'cite'; n: number };

/**
 * Split answer text into plain text and `[n]` citation markers. Only numbers
 * that name a real source become citations; anything else stays text. (The API
 * already strips fabricated citations; this keeps the UI honest regardless.)
 * `[1, 2]` and `[1][2]` both yield two citations.
 */
export function splitCitations(text: string, sourceCount: number): Segment[] {
  const out: Segment[] = [];
  const re = /\[(\d+(?:\s*,\s*\d+)*)\]/g;
  let last = 0;
  for (const m of text.matchAll(re)) {
    const nums = (m[1] ?? '').split(',').map((s) => Number(s.trim()));
    if (!nums.every((n) => Number.isInteger(n) && n >= 1 && n <= sourceCount)) continue;
    if (m.index > last) out.push({ kind: 'text', text: text.slice(last, m.index) });
    for (const n of nums) out.push({ kind: 'cite', n });
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push({ kind: 'text', text: text.slice(last) });
  return out;
}
