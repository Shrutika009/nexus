import { describe, expect, it } from 'vitest';

import { parseSse } from './sse';

function streamOf(...chunks: string[]): ReadableStream<Uint8Array> {
  const enc = new TextEncoder();
  return new ReadableStream({
    start(controller) {
      for (const c of chunks) controller.enqueue(enc.encode(c));
      controller.close();
    },
  });
}

async function collect(stream: ReadableStream<Uint8Array>) {
  const out = [];
  for await (const ev of parseSse(stream)) out.push(ev);
  return out;
}

describe('parseSse', () => {
  it('parses named events in order', async () => {
    const events = await collect(
      streamOf('event: meta\ndata: {"a":1}\n\nevent: delta\ndata: {"text":"hi"}\n\n'),
    );
    expect(events).toEqual([
      { event: 'meta', data: '{"a":1}' },
      { event: 'delta', data: '{"text":"hi"}' },
    ]);
  });

  it('reassembles events split anywhere across network chunks', async () => {
    const text = 'event: delta\ndata: {"text":"hello world"}\n\nevent: done\ndata: {}\n\n';
    const pieces = text.split('');
    expect(await collect(streamOf(...pieces))).toHaveLength(2);
  });

  it('treats a CRLF split across chunks as one line break', async () => {
    const events = await collect(streamOf('event: delta\r', '\ndata: x\r\n\r', '\n'));
    expect(events).toEqual([{ event: 'delta', data: 'x' }]);
  });

  it('joins multi-line data, ignores comments, defaults the event name', async () => {
    const events = await collect(streamOf(': keep-alive\n', 'data: one\ndata: two\n\n'));
    expect(events).toEqual([{ event: 'message', data: 'one\ntwo' }]);
  });

  it('decodes multi-byte characters split between chunks', async () => {
    const bytes = new TextEncoder().encode('data: café\n\n');
    const stream = new ReadableStream<Uint8Array>({
      start(c) {
        c.enqueue(bytes.slice(0, 10)); // splits the two-byte "é"
        c.enqueue(bytes.slice(10));
        c.close();
      },
    });
    expect(await collect(stream)).toEqual([{ event: 'message', data: 'café' }]);
  });

  it('does not emit an incomplete trailing event', async () => {
    expect(await collect(streamOf('event: delta\ndata: partial'))).toEqual([]);
  });
});
