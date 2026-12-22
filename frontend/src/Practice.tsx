import { Icon } from './Icons';
import { MathText } from './Math';
import { useRef, useState } from 'react';
import { api, post } from './api';
import { Empty, knowledge, type PageProps, type Assignment, type Exercise, type Mistake, type OpenExercise } from './shared';

// The seed bank also uses plain text for simple functions. Leave unfamiliar forms alone.
function Problem({ text = '' }: {text?: string}) {
  if (text.includes('$') || text.includes('\\')) return <MathText text={text}/>;
  const formatted = text.replace(/f\(x\)=[0-9x()+√²\-\/]+(?=[\s，。]|$)/g, expression => {
    const tex = expression.replace(/²/g, '^2')
      .replace(/√\(([x0-9+-]+)\)/g, '\\sqrt{$1}')
      .replace(/=(1|\\sqrt\{[x0-9+-]+\})\/\(([x0-9+-]+)\)$/, '=\\frac{$1}{$2}')
      .replace(/=1\/(\\sqrt\{[x0-9+-]+\})$/, '=\\frac{1}{$1}');
    return '$' + tex + '$';
  });
  return <MathText text={formatted}/>;
}

type ExerciseProps = PageProps & {
  exercises: Exercise[];
  assignments: Assignment[];
  query: string;
  setQuery: (value: string) => void;
  openExercise: OpenExercise;
};

export function Exercises({ token, active, exercises, assignments, busy, query, setQuery, action, refresh, openExercise }: ExerciseProps) {
  const [selected, setSelected] = useState<string[]>([]);
  async function assign() {
    await post(token, '/assignments', { exercise_ids: selected, title: '函数专项练习', purpose: 'generic', idempotency_key: crypto.randomUUID() });
    setSelected([]); await refresh();
  }

  if (!active) return null;
  const visible = exercises.filter(e => !query || (e.summary + e.knowledge_ids.map(k => knowledge[k]).join('')).includes(query));
  return <>
    {assignments.length > 0 && <section className="panel">
      <div className="section-title"><h2>练习清单</h2></div>
      {assignments.map(a => <div className="assignment" key={a.assignment_id}>
        <div>
          <h3>{a.title || '专项练习'}</h3>
          <span className="subtle">{a.completed_count} / {a.total_count} 题已作答 · {a.status === 'completed' ? '已完成' : '进行中'}</span>
        </div>
        <div className="assignment-buttons">
          {a.exercise_ids.map((e, i) => <button className="secondary" key={e} disabled={busy} onClick={() => action(() => openExercise(e, a.assignment_id))}>第 {i+1} 题</button>)}
        </div>
      </div>)}
    </section>}
    <section className="panel">
      <div className="section-title">
        <h2>题库 <span className="subtle">合成数据</span></h2>
        <button className="primary small" disabled={!selected.length || busy} onClick={() => action(assign)}>加入练习 · {selected.length}</button>
      </div>
      <div className="filter">
        <input aria-label="筛选题目" placeholder="搜索题目或知识点…" value={query} onChange={e => setQuery(e.target.value)}/>
        <span>{visible.length} 道题</span>
      </div>
      <div className="topics">
        {Object.entries(knowledge).map(([id,name]) => <button key={id} aria-pressed={query === name}
          onClick={() => setQuery(query === name ? '' : name)}>{name}</button>)}
      </div>
      {!visible.length && <p className="description">没有匹配的题目</p>}
      <div className="exercise-list">
        {visible.map(ex => <label className="exercise" key={ex.exercise_id}>
          <input type="checkbox"
            disabled={busy}
            checked={selected.includes(ex.exercise_id)}
            onChange={e => {
              const checked = e.currentTarget.checked;
              setSelected(old => checked ? [...old, ex.exercise_id] : old.filter(x => x !== ex.exercise_id));
            }}/>
          <div>
            <div className="tags">
              <span>{ex.exercise_id}</span>
              {ex.knowledge_ids.map(k => <span key={k}>{knowledge[k]}</span>)}
              <span>{ex.difficulty === 'easy' ? '基础' : ex.difficulty === 'medium' ? '进阶' : '挑战'}</span>
            </div>
            <p><Problem text={ex.summary}/></p>
          </div>
          <button type="button"
            disabled={busy}
            className="text-button"
            onClick={e => { e.preventDefault(); action(() => openExercise(ex.exercise_id)); }}>作答 <Icon name="next" size={15}/></button>
        </label>)}
      </div>
    </section>
  </>;
}

type AnswerProps = Omit<PageProps, 'active'> & {
  activeExercise: Exercise;
  activeAssignment: string | null;
  close: () => void;
};

export function Answer({ token, activeExercise, activeAssignment, close, action, busy, refresh }: AnswerProps) {
  const [answer, setAnswer] = useState('');
  const [feedback, setFeedback] = useState('');
  const answerRequest = useRef<{ fingerprint: string; key: string } | null>(null);
  async function submit() {
    const fingerprint = JSON.stringify([activeExercise.exercise_id, answer, activeAssignment]);
    if (answerRequest.current?.fingerprint !== fingerprint) answerRequest.current = { fingerprint, key: crypto.randomUUID() };
    const result = await post<{ grading: { status: string; feedback: string; correctness: string } }>(token, '/attempts', {
      exercise_id: activeExercise.exercise_id, student_answer: answer, assignment_id: activeAssignment, idempotency_key: answerRequest.current.key
    });
    setFeedback((result.grading.status === 'needs_review' ? '待复核 · ' : result.grading.correctness === 'correct' ? '回答正确 · ' : '再想一想 · ') + result.grading.feedback);
    await refresh();
  }

  return <div className="modal-backdrop" onClick={busy ? undefined : close}>
    <section role="dialog" aria-modal="true" aria-label="习题作答" className="modal" onClick={e => e.stopPropagation()}>
      <button className="close" aria-label="关闭作答" onClick={busy ? undefined : close}><Icon name="close"/></button>
      <span className="eyebrow">习题 · {activeExercise.exercise_id}</span>

      <p className="question-text"><Problem text={activeExercise.question}/></p>
      <label htmlFor="answer">你的作答</label>
      <textarea id="answer"
        disabled={busy}
        value={answer}
        onChange={e => { setAnswer(e.target.value); setFeedback(''); }}
        placeholder="输入答案，可使用 x≠2、区间、分数等表达"
        maxLength={16000}/>
      {feedback && <div role="status" className="feedback"><MathText text={feedback}/></div>}
      <button className="primary" disabled={!answer.trim() || busy} onClick={() => action(submit)}>提交并批改</button>
      <small>原始作答将被保存，重复练习不会覆盖历史答案。</small>
    </section>
  </div>;
}

export function Mistakes({ token, mistakes, busy, action, refresh }: Omit<PageProps, 'active'> & { mistakes: Mistake[] }) {
  const [detail, setDetail] = useState<{ question: string; answer: string; solution: string; student_answer: string; annotation: string; version: number; mistake_id: string }>();
  const [annotation, setAnnotation] = useState('');

  async function openNote(mistakeId: string) {
    const { results } = await api<{ results: {
      mistake: { annotation: string; version: number };
      exercise: { question: string; answer: string; solution: string };
      attempt: { student_answer: string };
    }[] }>(token, '/mistakes/' + mistakeId);
    const { exercise, attempt, mistake } = results[0];
    setDetail({ ...exercise, student_answer: attempt.student_answer, annotation: mistake.annotation,
      version: mistake.version, mistake_id: mistakeId });
    setAnnotation(mistake.annotation || '');
  }

  async function saveNote() {
    if (!detail) return;
    await api(token, '/mistakes/' + detail.mistake_id, {
      method: 'PATCH', body: JSON.stringify({ annotation, expected_version: detail.version }),
    });
    setDetail(undefined);
    await refresh();
  }

  return <>
    <section className="panel">
      <div className="section-title"><h2>错题记录</h2><span className="subtle">{mistakes.length} 条有效错题</span></div>
      {mistakes.length ? mistakes.map(m => <button className="mistake" key={m.mistake_id} disabled={busy} onClick={() => action(() => openNote(m.mistake_id))}>
        <Icon name="notes"/>
        <div><h3>{m.knowledge_ids.map(k => knowledge[k]).join(' · ')}</h3><p><Problem text={m.summary}/></p></div>
        <Icon name="next"/>
      </button>) : <Empty icon="notes" text="暂无错题" sub="只有确认错误的作答会进入错题笔记，待复核答案会单独保留。"/>}
    </section>
    {detail && <div className="modal-backdrop" onClick={busy ? undefined : () => setDetail(undefined)}>
      <section role="dialog" aria-modal="true" aria-label="错题详情" className="modal" onClick={e => e.stopPropagation()}>
        <button className="close" aria-label="关闭详情" onClick={busy ? undefined : () => setDetail(undefined)}><Icon name="close"/></button>
        <span className="eyebrow">错题详情</span>
        <h2><Problem text={detail.question}/></h2>
        <p>原始作答：<MathText text={detail.student_answer}/></p>
        <div className="feedback">参考答案：<MathText text={detail.answer}/><br/><MathText text={detail.solution}/></div>
        <label htmlFor="annotation">我的笔记</label>
        <textarea id="annotation" disabled={busy} value={annotation} onChange={e => setAnnotation(e.target.value)}/>
        <button className="primary" disabled={busy} onClick={() => action(saveNote)}>保存笔记</button>
      </section>
    </div>}
  </>;
}
