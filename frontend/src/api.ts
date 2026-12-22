export type Run = { status: string; stop_reason?: string | null };
export type RunEvent = {
  event_id: string;
  run_id: string;
  type: string;
  payload: Partial<Run> & { content?: string; tool?: string; reason?: string };
};

async function request(token: string, path: string, init: RequestInit) {
  const headers = new Headers(init.headers);
  headers.set('Authorization', 'Bearer ' + token);
  if (init.body) headers.set('Content-Type', 'application/json');
  const response = await fetch('/api' + path, { ...init, headers });
  if (response.ok) return response;

  const data = await response.json().catch(() => null);
  const detail = data?.detail;
  const message = Array.isArray(detail) ? detail.map(d => d.msg).join('，') : detail;
  throw new Error(data?.error?.message || message || '请求失败（HTTP ' + response.status + '）');
}

export async function api<T>(token: string, path: string, init: RequestInit = {}): Promise<T> {
  const response = await request(token, path, init);
  return response.json();
}

export function post<T>(token: string, path: string, body: unknown, signal?: AbortSignal) {
  return api<T>(token, path, { method: 'POST', body: JSON.stringify(body), signal });
}

// The server sends one JSON event per frame, with a monotonic database row ID.
export async function followRun(token: string, runId: string, signal: AbortSignal,
                                receive: (event: RunEvent) => void) {
  let cursor = '';
  for (let attempt = 0; attempt < 3; attempt++) {
    signal.throwIfAborted();
    try {
      const response = await request(token, '/runs/' + runId + '/events', {
        signal, headers: cursor ? { 'Last-Event-ID': cursor } : {},
      });
      if (!response.body) throw new Error('运行事件流为空');
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      try {
        while (true) {
          const chunk = await reader.read();
          if (chunk.done) break;
          buffer += decoder.decode(chunk.value, { stream: true });
          const frames = buffer.split(/\r?\n\r?\n/);
          buffer = frames.pop()!;
          for (const frame of frames) {
            const data = frame.split(/\r?\n/).find(line => line.startsWith('data:'));
            if (!data) continue;
            const event: RunEvent = JSON.parse(data.slice(5));
            if (event.run_id === runId && event.type === 'preview' && event.event_id === undefined) {
              signal.throwIfAborted();
              receive(event);
              continue;
            }
            if (event.run_id !== runId || !/^\d+$/.test(event.event_id)) {
              throw new Error('运行事件与请求不匹配');
            }
            if (cursor && BigInt(event.event_id) <= BigInt(cursor)) continue;
            signal.throwIfAborted();
            receive(event);
            cursor = event.event_id;
            if (event.type === 'run_finished') return true;
          }
        }
      } finally {
        await reader.cancel().catch(() => {});
      }
    } catch (error) {
      signal.throwIfAborted();
      if (!(error instanceof TypeError)) throw error; // fetch / stream transport failure
    }
  }
  return false;
}
