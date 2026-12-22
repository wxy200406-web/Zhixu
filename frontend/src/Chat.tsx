import { useEffect, useRef, useState } from 'react';
import { api, post, followRun, type Run } from './api';
import { Icon, Btn } from './Icons';
import { Answer, MathText, Plot } from './Math';
import { type PageProps } from './shared';

export type Message = { role: string; content: string; photo?: string };

async function preparePhoto(file: File) {
  if (!['image/jpeg', 'image/png', 'image/webp'].includes(file.type) || file.size > 12 * 1024 * 1024)
    throw new Error('请选择 12 MB 以内的 JPG、PNG 或 WebP 照片。');
  const bitmap = await createImageBitmap(file).catch(() => null);
  if (!bitmap) throw new Error('无法读取这张照片，请换一张。');
  try {
    const canvas = document.createElement('canvas');
    const scale = Math.min(1, 1600 / Math.max(bitmap.width, bitmap.height));
    canvas.width = Math.max(1, Math.round(bitmap.width * scale));
    canvas.height = Math.max(1, Math.round(bitmap.height * scale));
    const ctx = canvas.getContext('2d')!;
    ctx.fillStyle = 'white';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    const data = canvas.toDataURL('image/jpeg', 0.88);
    if (!data.startsWith('data:image/jpeg;base64,') || data.length > 2800000)
      throw new Error('照片过大，请裁剪题目后重试。');
    return data;
  } finally { bitmap.close(); }
}

function statusText(run: Partial<Run>) {
  if (run.status === 'success') return '已完成';
  if (run.status === 'cancelled') return '已取消';
  if (run.stop_reason === 'budget_exhausted') return run.status === 'partial' ? '已保留部分结果' : '本轮未完成';
  if (run.stop_reason === 'goal_incomplete') return '还有步骤未完成';
  if (run.stop_reason === 'completion_check_failed') return '未能核实全部结果';
  return run.stop_reason || '已停止';
}

export function Chat({ active, token, busy, action, refresh, initial, remember, lock }: PageProps & {
  initial: { id: string; messages: Message[] };
  remember: (id: string, title: string) => void;
  lock: (value: boolean) => void;
}) {
  const [question, setQuestion] = useState('');
  const [photo, setPhoto] = useState('');
  const [reading, setReading] = useState(false);
  const [photoError, setPhotoError] = useState('');
  const picker = useRef<HTMLInputElement>(null);
  async function attach(file?: File) {
    if (!file || reading || busy) return;
    setReading(true);
    setPhoto('');
    setPhotoError('');
    try { setPhoto(await preparePhoto(file)); }
    catch (error) { setPhotoError(error instanceof Error ? error.message : '照片读取失败'); }
    finally { setReading(false); }
  }
  const [session, setSession] = useState(initial.id);
  const [messages, setMessages] = useState<Message[]>(initial.messages);
  const [runId, setRunId] = useState('');
  const [status, setStatus] = useState('');
  const [draft, setDraft] = useState('');
  const [stopping, setStopping] = useState(false);
  const [stopError, setStopError] = useState('');
  const pending = useRef<{ content: string; photo: string; key: string } | null>(null);
  const stream = useRef<AbortController | null>(null);
  useEffect(() => () => stream.current?.abort(), []);

  async function watch(id: string, sessionId: string, resume = false) {
    const controller = new AbortController();
    stream.current = controller;
    setStatus('正在思考');
    setStopError('');
    try {
      const finished = await followRun(token, id, controller.signal, event => {
        const p = event.payload;
        if (event.type === 'preview') {
          setDraft(p.content || '');
          setStatus(p.content ? '正在生成，内容以最终回答为准' : '正在思考');
        } else setDraft('');
        if (event.type === 'progress') {
          setStatus('正在核对学习记录');
        }
        if (event.type === 'final' && !resume) {
          setMessages(old => [...old, { role: 'assistant', content: p.content || '' }]);
        }
        if (event.type === 'run_finished') setStatus(statusText(p));
      });
      // A restart may close the stream without a terminal event. Recover from persisted state.
      if (!finished || resume) {
        const run = await api<Run>(token, '/runs/' + id, { signal: controller.signal });
        if (run.status === 'running') throw new Error('事件连接中断，运行仍在继续');
        const history = await api<{ messages: Message[] }>(token, '/sessions/' + sessionId + '/messages',
          { signal: controller.signal });
        setMessages(history.messages);
        setStatus(statusText(run));
      }
      lock(false);
      setRunId('');
    } catch (error) {
      setStatus('连接中断，请重新连接');
      throw error;
    } finally {
      setDraft('');
      stream.current = null;
    }
    await refresh();
  }

  async function send() {
    if ((!question.trim() && !photo) || reading || runId || stopping || busy) return;
    const content = photo ? '【图片提问】' + (question.trim() || '请讲解图中的数学题，给出关键步骤。') : question;
    setStatus('');
    const sending = new AbortController();
    stream.current = sending;
    let sessionId = session;
    if (!sessionId) {
      sessionId = (await post<{ session_id: string }>(token, '/sessions', {}, sending.signal)).session_id;
      sending.signal.throwIfAborted();
      setSession(sessionId);
      remember(sessionId, content);
    }
    // If the POST response was lost, retry the same submission with its original key.
    if (pending.current?.content !== content || pending.current.photo !== photo)
      pending.current = { content, photo, key: crypto.randomUUID() };
    const run = await post<{ run_id: string }>(token, '/sessions/' + sessionId + (photo ? '/photos' : '/messages'), {
      session_id: sessionId, content, idempotency_key: pending.current.key,
      ...(photo ? { image: photo.split(',')[1] } : {}),
    }, sending.signal);
    sending.signal.throwIfAborted();
    pending.current = null;
    setQuestion('');
    setPhoto('');
    setMessages(old => [...old, { role: 'user', content, photo }]);
    lock(true);
    setRunId(run.run_id);
    await watch(run.run_id, sessionId);
  }

  async function stop() {
    setStopping(true);
    setStopError('');
    try {
      await post(token, '/runs/' + runId + '/cancel', {});
    } catch (error) {
      setStopError(error instanceof Error ? error.message : '停止请求失败');
    } finally {
      setStopping(false);
    }
  }

  const input = useRef<HTMLTextAreaElement>(null);
  const flow = useRef<HTMLDivElement>(null);
  const [symbols, setSymbols] = useState(false);
  const [graph, setGraph] = useState(false);
  const [copied, setCopied] = useState(-1);
  useEffect(() => {
    if (flow.current) flow.current.scrollTop = flow.current.scrollHeight;
  }, [messages, graph, active, draft]);

  if (!active) return null;
  const empty = !messages.length && !graph;
  return <section className={empty ? 'chat empty' : 'chat'}>
    {!empty && <div className="flow" ref={flow}><article>
      {messages.map((m, i) => m.role === 'user'
        ? <div className="bubble" key={i}>{m.photo && <img className="sent-photo" src={m.photo} alt="本轮题目"/>}<MathText text={m.content}/></div>
        : m.role === 'assistant' && <div className="reply" key={i}>
          <Answer text={m.content}/>
          <div className="row"><Btn name={copied === i ? 'check' : 'copy'} label="复制回答" onClick={() =>
            action(async () => { await navigator.clipboard.writeText(m.content); setCopied(i); setTimeout(() => setCopied(-1), 1500); })}/></div>
        </div>)}
      {draft && <div className="reply" data-preview="true"><Answer text={draft}/></div>}
      {graph && <Plot/>}
    </article></div>}
    <div className="dock">
      {empty && <div className="welcome"><h1>今天想学点什么？</h1></div>}
      <div className="run-status" role="status">
        {status !== '已完成' && status}
        {runId && !busy && <button className="text-button" onClick={() => action(() => watch(runId, session, true))}>重新连接</button>}
        {runId && <button className="text-button" disabled={stopping} onClick={stop}>停止运行</button>}
        {runId && stopError && <span role="alert">{stopError}</span>}
      </div>
      {symbols && <div className="symbols">{['²','√','π','≤','≥','≠','∞','÷','×','∈'].map(s =>
        <button key={s} onClick={() => {
          const el = input.current!;
          el.setRangeText(s, el.selectionStart, el.selectionEnd, 'end');
          setQuestion(el.value);
          el.focus();
        }} disabled={question.length >= 12000 || (busy && !runId)}>{s}</button>)}</div>}
      <form className="composer" onSubmit={e => { e.preventDefault(); action(send); }}>
        <input hidden ref={picker} type="file" accept="image/jpeg,image/png,image/webp"
          onChange={e => { attach(e.target.files?.[0]); e.target.value = ''; }}/>
        {reading && <small role="status">正在处理照片…</small>}
        {photoError && <small role="alert">{photoError}</small>}
        {photo && <div className="attachment row">
          <img src={photo} alt="题目预览"/>
          <small>发送后图片将交给当前模型，需支持识图。历史记录只保留文字。</small>
          <button type="button" aria-label="移除照片" disabled={busy} onClick={() => setPhoto('')}><Icon name="close"/></button>
        </div>}
        <textarea onPaste={e => {
          const file = e.clipboardData.files[0];
          if (file && !busy) { e.preventDefault(); attach(file); }
        }} ref={input} aria-label="数学问题" placeholder="问知序一个数学问题…" value={question} disabled={busy && !runId}
          onChange={e => setQuestion(e.target.value)} maxLength={photo ? 11994 : 12000}
          onKeyDown={e => {
            if (e.key === 'Enter' && !e.nativeEvent.isComposing && !e.shiftKey) {
              e.preventDefault();
              e.currentTarget.form?.requestSubmit();
            }
          }}/>
        <div className="row">
          <button type="button" className="formulaBtn" disabled={busy || reading} aria-label="上传照片" title="上传照片或粘贴截图"
            onClick={() => picker.current?.click()}><Icon name="photo"/><span>照片</span></button>
          <button type="button" className="formulaBtn" aria-expanded={symbols} onClick={() => setSymbols(!symbols)}><Icon name="math"/>数学符号</button>
          <button type="button" className="formulaBtn" aria-expanded={graph} onClick={() => setGraph(!graph)}><Icon name="graph"/>抛物线平移</button>
          <button className="send" aria-label="发送" disabled={(!question.trim() && !photo) || reading || busy || !!runId || stopping}><Icon name="up" size={21}/></button>
        </div>
      </form>
      {empty && <div className="examples">{([
        ['graph','图像平移','为什么 y = (x − 2)² 的图像向右平移？'],
        ['math','根式定义域','根号里面可以是零吗？'],
        ['book','解不等式','怎么解 x² − 5x + 6 < 0？'],
      ] as const).map(([icon,label,prompt]) => <button key={label} disabled={busy} onClick={() => {
        setQuestion(prompt); input.current?.focus(); if (icon === 'graph') setGraph(true);
      }}><Icon name={icon}/>{label}</button>)}</div>}
    </div>
  </section>;
}
