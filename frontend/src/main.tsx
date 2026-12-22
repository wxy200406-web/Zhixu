import React, { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';
import { api, post } from './api';
import { Btn, Icon, Logo } from './Icons';
import { Chat, type Message } from './Chat';
import { Planning } from './Planning';
import { Answer, Exercises, Mistakes } from './Practice';
import { Empty, knowledge, type Profile, type Progress, type Assignment, type Exercise,
  type Health, type Mistake, type Task, type PageProps } from './shared';

type Tab = 'chat' | 'exercises' | 'mistakes' | 'diagnosis' | 'planning';
type Evidence = { knowledge_id: string; score: number | null; sample_count: number; correct_count: number };
const labels: Record<Tab, string> = { chat: '数学助手', exercises: '我的练习', mistakes: '错题本', diagnosis: '学习分析', planning: '学习计划' };
type Session = { session_id: string; created_at: string; purpose?: string };

async function loadWorkspace(token: string, signal?: AbortSignal) {
  const [me, progress, exercises, assignments, mistakes, tasks, sessions, health] = await Promise.all([
    api<{ state: Profile }>(token, '/me', { signal }),
    api<Progress>(token, '/progress', { signal }),
    api<{ results: Exercise[] }>(token, '/exercises', { signal }),
    api<{ assignments: Assignment[] }>(token, '/assignments', { signal }),
    api<{ results: Mistake[] }>(token, '/mistakes', { signal }),
    api<{ tasks: Task[] }>(token, '/tasks', { signal }),
    api<{ sessions: Session[] }>(token, '/sessions', { signal }),
    api<Health>(token, '/health', { signal }),
  ]);
  return { profile: me.state, progress, exercises: exercises.results, assignments: assignments.assignments,
    mistakes: mistakes.results, tasks: tasks.tasks, sessions: sessions.sessions, health };
}

const desktop = !!document.querySelector('meta[name=zhixu]');
function App() {
  const [token, setToken] = useState(desktop ? 'desktop' : sessionStorage.getItem('education-token') || '');
  const [loginError, setLoginError] = useState('');

  function logout(error = '') {
    sessionStorage.removeItem('education-token');
    setLoginError(error);
    setToken('');
  }

  if (!token) return <Login error={loginError} login={setToken} busy={false}/>;
  return <Workspace key={token} token={token} logout={logout}/>;
}

function Login({ error, login, busy }: { error: string; login: (value: string) => void; busy: boolean }) {
  const [loginValue, setLoginValue] = useState('');
  return <main className="entry">
    <form className="entry-form" onSubmit={e => { e.preventDefault(); if (!busy) login(loginValue); }}>
      <div className="brand"><Logo/>知序</div>
      <label htmlFor="token">访问令牌</label>
      <input id="token"
        type="password"
        disabled={busy}
        autoComplete="off"
        value={loginValue}
        onChange={e => setLoginValue(e.target.value)}
        placeholder="输入个人访问令牌"
        required/>
      <button disabled={busy} className="primary">{busy ? '正在连接…' : '进入学习空间'}</button>
      {error && <div role="alert" className="error">{error}</div>}
      <small>本地学习空间 · 合成题库</small>
    </form>
  </main>;

}

function Workspace({ token, logout }: { token: string; logout: (error?: string) => void }) {
  const [data, setData] = useState<Awaited<ReturnType<typeof loadWorkspace>>>();
  const [attempt, setAttempt] = useState<{ exercise: Exercise; assignment: string | null }>();
  const [tab, setTab] = useState<Tab>('chat');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [query, setQuery] = useState('');

  useEffect(() => {
    const controller = new AbortController();
    loadWorkspace(token, controller.signal).then(result => {
      if (controller.signal.aborted) return;
      sessionStorage.setItem('education-token', token);
      setData(result);
    }).catch(error => {
      if (!controller.signal.aborted) logout(error.message);
    });
    return () => controller.abort();
  }, [token]);

  async function action(fn: () => Promise<void>) {
    if (busy) return;
    setError('');
    setBusy(true);
    try {
      await fn();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  async function refresh() {
    setData(await loadWorkspace(token));
  }

  async function openExercise(exerciseId: string, assignment: string | null = null) {
    const { results } = await api<{ results: Exercise[] }>(token, '/exercises/' + exerciseId);
    setAttempt({ exercise: results[0], assignment });
  }

  const [open, setOpen] = useState(() => innerWidth > 800);
  const [filter, setFilter] = useState('');
  const [titles, setTitles] = useState<Record<string,string>>({});
  const [selected, setSelected] = useState('');
  const [thread, setThread] = useState({ id: '', messages: [] as Message[], revision: 0 });
  const [locked, setLocked] = useState(false);
  const pages = [
    ['exercises','book'], ['mistakes','notes'], ['planning','calendar'], ['diagnosis','chart'],
  ] as const;

  function navigate(page: Tab) {
    setTab(page);
    setError('');
    if (innerWidth <= 800) setOpen(false);
  }

  function remember(id: string, title: string) {
    setSelected(id);
    if (title) setTitles(old => ({...old, [id]: title.trim().slice(0, 40)}));
  }

  async function switchChat(id: string) {
    if (id && id === selected) return navigate('chat');
    const messages = id ? (await api<{messages: Message[]}>(token, '/sessions/' + id + '/messages')).messages : [];
    remember(id, messages.find(m => m.role === 'user')?.content || '');
    setThread({ id, messages, revision: thread.revision + 1 });
    navigate('chat');
  }

  if (!data) return <Login error="" login={() => {}} busy/>;
  const { profile, progress, exercises, assignments, mistakes, tasks, health, sessions } = data;
  const actions = { token, busy, action, refresh };
  const history = sessions.filter(s => s.purpose !== 'memory_correction')
    .sort((a,b) => Date.parse(b.created_at) - Date.parse(a.created_at))
    .map(s => ({ id:s.session_id, title:titles[s.session_id] || new Date(s.created_at).toLocaleString('zh-CN') }))
    .filter(s => s.title.includes(filter.trim()));

  return <div className={open ? 'shell open' : 'shell'}>
    {open && <button className="shade" aria-label="收起导航" onClick={() => setOpen(false)}/>}
    <aside>
      <div className="brand"><Logo/>知序<Btn name="panel" label="收起侧栏" onClick={() => setOpen(false)}/></div>
      <button className="new" disabled={busy || locked} onClick={() => action(() => switchChat(''))}><Icon name="new"/>新对话</button>
      <nav aria-label="主导航">
        {pages.map(([key,icon]) => <button key={key} className={tab === key ? 'current' : ''} onClick={() => navigate(key)}>
          <Icon name={icon}/>{labels[key]}
        </button>)}
      </nav>
      <label className="row history"><input type="search" aria-label="筛选历史对话" placeholder="历史对话" value={filter} onChange={e => setFilter(e.target.value)}/><Icon name="search"/></label>
      <div className="recent">
        {history.map(({id,title}) => <button key={id} disabled={busy || locked}
          className={selected === id && tab === 'chat' ? 'current' : ''} onClick={() => action(() => switchChat(id))}><span>{title}</span></button>)}
        {!history.length && <small>{filter ? '没有匹配的标题' : '暂无对话'}</small>}
      </div>
      <div className="user"><span>{profile.grade?.[0] || '学'}</span>{profile.grade || '学习者'}
        {desktop ? <a href="/settings">模型设置</a> : <button className="account icon" aria-label="退出登录" title="退出登录" onClick={() => logout()}><Icon name="logout"/></button>}
      </div>
    </aside>
    <main>
      <header>
        {!open && <Btn name="panel" label="展开侧栏" onClick={() => setOpen(true)}/>}
        {tab === 'chat' && <strong>{labels.chat}</strong>}
        {tab !== 'chat' && <button className="secondary" onClick={() => navigate('chat')}>返回对话</button>}
        {tab === 'chat' && !health.model_configured && <small>模型未配置</small>}
      </header>
      {error && <div className="error" role="alert">{error}<Btn name="close" label="关闭错误" onClick={() => setError('')}/></div>}
      <Chat {...actions} key={thread.revision} active={tab === 'chat'} initial={thread} remember={remember} lock={setLocked}/>
      <div className="flow" hidden={tab === 'chat'} ref={node => { if (node && node.dataset.page !== tab) { node.scrollTop = 0; node.dataset.page = tab; } }}>
        <div className="sheet">
          <h1>{labels[tab]}</h1>
          <Exercises {...actions} active={tab === 'exercises'} exercises={exercises} assignments={assignments}
            query={query} setQuery={setQuery} openExercise={openExercise}/>
          {tab === 'mistakes' && <Mistakes {...actions} mistakes={mistakes}/>}
          <Diagnosis {...actions} active={tab === 'diagnosis'} profile={profile} health={health}/>
          <Planning {...actions} active={tab === 'planning'} profile={profile} progress={progress}
            tasks={tasks} openExercise={openExercise}/>
        </div>
      </div>
    </main>

    {attempt && <Answer {...actions}
      activeExercise={attempt.exercise}
      activeAssignment={attempt.assignment}
      close={() => setAttempt(undefined)}/>}
  </div>;
}

type Attempt = { grading_status: string; correctness: string };
type History = { attempts: Attempt[]; next_cursor?: string };

function Trend({ token }: {token: string}) {
  const [history, setHistory] = useState<History>();
  const [error, setError] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    api<History>(token, '/attempts', {signal:controller.signal}).then(setHistory)
      .catch(e => { if (!controller.signal.aborted) setError(e.message); });
    return () => controller.abort();
  }, [token]);
  if (error) return <div role="alert">{error}</div>;
  if (!history) return <p>读取作答记录…</p>;
  const graded = history.attempts.filter(a => a.grading_status === 'graded');
  let correct = 0;
  const rates = graded.map((a,i) => {
    if (a.correctness === 'correct') correct++;
    return correct / (i + 1);
  });
  const points = rates.map((rate,i) => [48 + i * 560 / Math.max(1,rates.length - 1), 162 - rate * 144]);
  return <>
    {history.next_cursor && <small>仅统计最早的 {history.attempts.length} 条作答</small>}
    <div className="stats">
      <div><small>已批改</small><strong>{graded.length}</strong></div>
      <div><small>答对</small><strong>{correct}</strong></div>
      <div><small>正确率</small><strong>{graded.length ? Math.round(correct * 100 / graded.length) + '%' : '—'}</strong></div>
    </div>
    <h2>累计正确率</h2>
    {points.length < 2 ? <p className="description">至少两次已批改作答后显示趋势</p> :
      <svg className="trend" viewBox="0 0 640 200" role="img" aria-label="按批改作答顺序的累计正确率">
        {[0,25,50,75,100].map(v => <g key={v} transform={'translate(0 ' + (162 - v * 1.44) + ')'}>
          <text y="4">{v}%</text><path d="M48 0H608" stroke="#e7eae9" strokeDasharray="4 4"/>
        </g>)}
        <polygon points={'48,162 ' + points.join(' ') + ' 608,162'} fill="#057c6710"/>
        <polyline points={points.join(' ')} stroke="#057c67" fill="none" strokeWidth="2.5"/>
        {points.map(([x,y],i) => <circle key={i} cx={x} cy={y} r="3" fill="#057c67">
          <title>第 {i+1} 次 · {Math.round(rates[i]*100)}%</title></circle>)}
        <text x="48" y="190">第 1 次</text><text x="608" y="190" textAnchor="end">第 {graded.length} 次</text>
      </svg>}
  </>;
}

function Diagnosis({ token, busy, action, refresh, active, profile, health }: PageProps & { profile: Profile; health: Health }) {
  const [evidence, setEvidence] = useState<Evidence[]>();
  const [focusKnowledge, setFocusKnowledge] = useState('K01');

  useEffect(() => setEvidence(undefined), [profile.state_version]);
  async function showEvidence() {
    const data = await api<{ statistics: Evidence[] }>(token, '/diagnoses/evidence?knowledge_id=' + focusKnowledge);
    setEvidence(data.statistics);
  }

  async function diagnose() {
    await post(token, '/diagnoses', { knowledge_ids: [focusKnowledge], idempotency_key: crypto.randomUUID() });
    await refresh();
  }

  if (!active) return null;
  return <>
    <Trend token={token}/>
    <section className="panel">
      <div className="section-title"><h2>知识点诊断</h2></div>
      <div className="inline-controls">
        <select aria-label="诊断知识点"
            disabled={busy}
            value={focusKnowledge}
            onChange={e => { setFocusKnowledge(e.target.value); setEvidence(undefined); }}>
          {Object.entries(knowledge).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
        </select>
        <button className="secondary" disabled={busy} onClick={() => action(showEvidence)}>查看当前统计</button>
        <button className="primary small" disabled={busy || !health?.model_configured} onClick={() => action(diagnose)}>生成证据诊断</button>
      </div>
      {evidence?.map(m => <div className="feedback" key={m.knowledge_id}>{knowledge[m.knowledge_id]} · {m.correct_count} / {m.sample_count} 次作答正确 · {m.score === null ? '暂无足够证据' : `正确率 ${Math.round(m.score*100)}%`}<br/>此统计不会直接修改已保存的学生状态。</div>)}
    </section>
    <section className="panel">
      <div className="section-title"><h2>已保存的诊断</h2><span className="subtle">学生状态版本 {profile?.state_version}</span></div>
      <p className="description">有效作答正确率不代表掌握概率。</p>
      {profile?.mastery?.length ? profile.mastery.map(m => <div className="bar" key={m.knowledge_id}>
        <span>{knowledge[m.knowledge_id] || m.knowledge_id}</span>
        <div><i style={{ width: `${(m.score || 0)*100}%` }}/></div>
        <b>{m.score === null ? '证据不足' : `${Math.round(m.score*100)}%`}</b>
        <small>{m.sample_count} 次有效作答</small>
      </div>) : <Empty icon="chart" text="还没有诊断记录" sub="先积累作答证据，再生成有依据的诊断。"/>}
    </section>
  </>;
}

createRoot(document.getElementById('root')!).render(<React.StrictMode><App/></React.StrictMode>);
