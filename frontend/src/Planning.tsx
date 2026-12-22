import { useEffect, useState } from 'react';
import { api, post } from './api';
import { Empty, TaskRow, knowledge, type OpenExercise, type PageProps, type Profile, type Progress, type Task } from './shared';

type Plan = { plan_id: string; goal: string; start_date: string; end_date: string; status: string };
type ReminderSettings = {
  version: number; available: boolean; task_reminders: boolean; monitor_learning: boolean;
  open_analysis: boolean; quiet_start_minute: number; quiet_end_minute: number;
  action_suggestions: boolean; prepare_resources: boolean; action_policy: 'rules' | 'model';
};
type Reminder = { notification_id: string; title: string; task_title?: string; date: string };
type ProactiveAction = {
  action_id: string; action_type: string; state: string; version: number; payload_hash?: string; reason?: string;
  execute_at?: string; payload?: { exercise_id: string; knowledge_ids: string[]; estimated_minutes: number };
  artifact?: { kind: string; id: string };
};
type ActionSetting = 'task_reminders' | 'monitor_learning' | 'open_analysis' | 'action_suggestions' | 'prepare_resources';
const actionStates: Record<string, string> = {
  awaiting_approval: '待确认', scheduled: '已安排', succeeded: '已执行', failed: '执行失败', cancelled: '已取消', expired: '已过期',
};
const actionReasons: Record<string, string> = {
  deferred_by_resources: '已等候可用时间', consent_changed: '授权已更新', student_reject: '已拒绝',
  student_cancel: '已撤回', evidence_changed: '证据已更新', need_changed: '需求已更新', profile_changed: '学习设置已更新',
  exercise_already_attempted: '已作答同一题', exercise_already_assigned: '同一题已分配', window_ended: '有效期已结束',
};

type Props = PageProps & {
  profile: Profile;
  progress: Progress;
  tasks: Task[];
  openExercise: OpenExercise;
};

async function loadPlanning(token: string, signal?: AbortSignal) {
  const [plans, settings, inbox, suggestions] = await Promise.all([
    api<{ plans: Plan[] }>(token, '/plans', { signal }),
    api<ReminderSettings>(token, '/proactive/settings', { signal }),
    api<{ notifications: Reminder[] }>(token, '/proactive/notifications?limit=5', { signal }),
    api<{ actions: ProactiveAction[] }>(token, '/proactive/actions', { signal }),
  ]);
  return { plans: plans.plans, reminderSettings: settings, reminders: inbox.notifications, proactiveActions: suggestions.actions };
}

export function Planning({ token, active, profile, progress, tasks, openExercise, busy, action, refresh }: Props) {
  const [data, setData] = useState<Awaited<ReturnType<typeof loadPlanning>>>();
  const [loadError, setLoadError] = useState('');
  const [focusKnowledge, setFocusKnowledge] = useState('K01');
  const [planGoal, setPlanGoal] = useState('函数定义域专项复习');
  const [planStart, setPlanStart] = useState(new Date().toLocaleDateString('sv-SE', { timeZone: 'Asia/Shanghai' }));
  const [planEnd, setPlanEnd] = useState(new Date(Date.now()+13*86400000).toLocaleDateString('sv-SE', { timeZone: 'Asia/Shanghai' }));
  const [dailyMinutes, setDailyMinutes] = useState(30);
  const [defaultMinutes, setDefaultMinutes] = useState('');

  useEffect(() => {
    setDefaultMinutes(String(profile.daily_available_minutes ?? ''));
  }, [profile.daily_available_minutes]);

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    setLoadError('');
    setData(undefined);
    loadPlanning(token, controller.signal).then(result => {
      if (!controller.signal.aborted) setData(result);
    }).catch(error => {
      if (!controller.signal.aborted) setLoadError(error.message);
    });
    return () => controller.abort();
  }, [active, token, profile]);

  async function confirmTask(task: Task) {
    await post(token, '/tasks/' + task.task_id + '/confirm', {
      confirmation: '我确认已完成', expected_version: task.version,
    });
    await refresh();
  }

  async function savePlan() {
    const dates = { start_date: planStart, end_date: planEnd };
    await post(token, '/plans', {
      plan_id: null, goal: planGoal, ...dates, idempotency_key: crypto.randomUUID(),
      milestones: [{ title: knowledge[focusKnowledge] + '专项巩固', knowledge_ids: [focusKnowledge], ...dates }],
    });
    await refresh();
  }

  async function generate(planId: string) {
    await post(token, '/tasks/generate', {
      plan_id: planId, start_date: planStart, window_days: 3,
      daily_minutes_override: dailyMinutes, idempotency_key: crypto.randomUUID(),
    });
    await refresh();
  }

  async function updateActionSettings(changes: Partial<Pick<ReminderSettings, ActionSetting | 'action_policy'>>) {
    if (!data) return;
    const { version, available: _available, ...settings } = data.reminderSettings;
    const result = await api<ReminderSettings>(token, '/proactive/settings', {
      method: 'PUT', body: JSON.stringify({ ...settings, ...changes, expected_version: version })
    });
    setData({ ...data, reminderSettings: result });
  }

  async function decide(item: ProactiveAction, decision: 'approve' | 'reject' | 'cancel') {
    await post(token, '/proactive/actions/' + item.action_id + '/' + decision,
      { expected_version: item.version, ...(decision === 'approve' ? { payload_hash: item.payload_hash } : {}) });
    await refresh();
  }

  async function saveDefaultMinutes() {
    await api(token, '/preferences', { method: 'PATCH', body: JSON.stringify({
      daily_available_minutes: Number(defaultMinutes), expected_state_version: profile.state_version,
    }) });
    await refresh();
  }


  const [day, setDay] = useState('');
  if (!active) return null;
  if (loadError) return <div role="alert" className="error">
    {loadError}
    <button disabled={busy} onClick={() => action(refresh)}>刷新</button>
  </div>;
  if (!data) return <p role="status">正在加载计划…</p>;
  const { plans, reminderSettings, reminders, proactiveActions } = data;
  const dates = [...new Set(tasks.map(t => t.date))].sort();
  const selected = dates.includes(day) ? day : '';
  const visible = tasks.filter(t => !selected || t.date === selected);
  return <>
    <div className="section-title">
      <h2>到期任务 · {progress.completed_count} / {progress.due_count}</h2>
      <small>{progress.overdue_count} 项逾期</small>
    </div>
    <progress aria-label="到期任务完成率" max={1} value={progress.completion_rate ?? 0}/>
    {dates.length > 0 && <div className="week">
      <button className={!selected ? 'selected' : ''} onClick={() => setDay('')}>全部</button>
      {dates.map(date => <button key={date} className={selected === date ? 'selected' : ''} title={date} onClick={() => setDay(date)}>
        <small>{new Date(date+'T12:00:00').toLocaleDateString('zh-CN',{weekday:'short'})}</small>
        <strong>{date.slice(5).replace('-', '/')}</strong><i/>
      </button>)}
    </div>}
    <section>
      {visible.length ? visible.map(t => <div className="task-with-action" key={t.task_id}>
        <TaskRow task={t}/>
        {!['exercise', 'test'].includes(t.type) && !['completed', 'cancelled'].includes(t.status) && <button className="secondary" disabled={busy} onClick={() => action(() => confirmTask(t))}>我已完成</button>}
      </div>) : <Empty icon="calendar" text="暂时没有学习任务" sub="创建复习计划后，可根据有效诊断安排三日滚动任务。"/>}
    </section>
    <section className="panel">
      <div className="section-title"><h2>新建复习计划</h2><span className="subtle">每日时间是本次安排的临时约束</span></div>
      <form className="plan-form" onSubmit={e => { e.preventDefault(); action(savePlan); }}>
        <label>复习目标<input required value={planGoal} onChange={e => setPlanGoal(e.target.value)} maxLength={200}/></label>
        <label>开始日期<input required type="date" value={planStart} onChange={e => setPlanStart(e.target.value)}/></label>
        <label>结束日期<input required type="date" value={planEnd} min={planStart} onChange={e => setPlanEnd(e.target.value)}/></label>
        <label>知识点<select value={focusKnowledge} onChange={e => setFocusKnowledge(e.target.value)}>
          {Object.entries(knowledge).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
        </select></label>
        <label>每日分钟<input required type="number" min={1} max={480} value={dailyMinutes} onChange={e => setDailyMinutes(Number(e.target.value))}/></label>
        <button className="primary small" disabled={busy}>保存计划</button>
      </form>
      {plans.filter(p => p.status === 'active').map(p => <div className="assignment" key={p.plan_id}>
        <div><h3>{p.goal}</h3><span className="subtle">{p.start_date} 至 {p.end_date}</span></div>
        <button className="secondary" disabled={busy} onClick={() => action(() => generate(p.plan_id))}>根据有效诊断安排三天</button>
      </div>)}
    </section>
    {(reminderSettings.available || reminderSettings.task_reminders || reminders.length > 0) &&
        <section className="panel">
      <div className="section-title">
        <h2>站内到期提醒</h2>
        <button className="text-button" disabled={busy}
            onClick={() => action(refresh)}>刷新</button>
      </div>
      <label className="inline-controls"><input type="checkbox"
        checked={reminderSettings.task_reminders}
        disabled={busy || (!reminderSettings.available && !reminderSettings.task_reminders)}
        onChange={e => { const task_reminders = e.currentTarget.checked; action(() => updateActionSettings({ task_reminders })); }} />
            接收当天待完成的学习任务提醒
          </label>
      {reminders.length ? <ul>
        {reminders.map(reminder => <li key={reminder.notification_id}>
            {reminder.task_title || reminder.title} · {reminder.date}
          </li>)}
      </ul> : <p className="description">暂无提醒</p>}
    </section>}
    {reminderSettings.available && <section className="panel">
      <div className="section-title">
        <h2>学习建议</h2>
        <button className="text-button" disabled={busy}
          onClick={() => action(refresh)}>刷新</button>
      </div>
      <details><summary>建议设置</summary>
      {([
          ['monitor_learning', '根据已批改作答和任务记录查找复习需求'],
          ['open_analysis', '用模型分析近期相关问题'],
          ['action_suggestions', '接收待确认的验证练习建议'],
          ['prepare_resources', '为次日练习任务准备题目草稿'],
        ] as [ActionSetting, string][]).map(([key, label]) =>
          <label key={key} className="inline-controls">
        <input type="checkbox"
          checked={reminderSettings[key]}
          disabled={busy}
          onChange={e => { const enabled = e.currentTarget.checked; action(() => updateActionSettings({ [key]: enabled })); }} />
        {label}
      </label>)}
      {reminderSettings.action_suggestions && <label className="inline-controls">验证练习决策方式
          <select value={reminderSettings.action_policy}
          disabled={busy}
          onChange={e => { const action_policy = e.currentTarget.value as ReminderSettings['action_policy']; action(() => updateActionSettings({ action_policy })); }}>
        <option value="rules">规则</option>
        <option value="model">模型评审</option>
      </select>
        </label>}
      {reminderSettings.action_suggestions && <form className="inline-controls"
          onSubmit={e => { e.preventDefault(); action(saveDefaultMinutes); }}>
        <label htmlFor="default-study-minutes">每日可用学习时间（分钟）</label>
        <input id="default-study-minutes"
          type="number"
          min={1}
          max={1440}
          required
          value={defaultMinutes}
          onChange={e => setDefaultMinutes(e.target.value)} />
        <button className="secondary" disabled={busy}>保存时间</button>
      </form>}
      </details>
      {proactiveActions.filter(item => item.action_type !== 'send_reminder').map(item =>
          <div className="assignment" key={item.action_id}>
        <div>
          <h3>
            {item.action_type === 'verification_exercise' ? '验证练习' : '次日题目草稿'}
            {item.payload?.exercise_id ? ' · ' + item.payload.exercise_id : ''}
          </h3>
          <p className="subtle">
            {item.payload?.knowledge_ids.map(key => knowledge[key] || key).join(' · ')}
            {item.payload?.estimated_minutes ? ' · 约 ' + item.payload.estimated_minutes + ' 分钟' : ''}
          </p>
          <p className="subtle">
            {actionStates[item.state] || item.state}
            {item.reason && actionReasons[item.reason] ? ' · ' + actionReasons[item.reason] : ''}
            {item.state === 'scheduled' && item.execute_at ? ' · ' + new Date(item.execute_at).toLocaleString('zh-CN') : ''}
          </p>
        </div>
        <div className="assignment-buttons">
          {item.state === 'awaiting_approval' && <>
            <button className="primary small" disabled={busy} onClick={() => action(() => decide(item, 'approve'))}>确认分配</button>
            <button className="secondary" disabled={busy} onClick={() => action(() => decide(item, 'reject'))}>拒绝</button>
          </>}
          {item.state === 'scheduled' && <button className="secondary" disabled={busy}
                onClick={() => action(() => decide(item, 'cancel'))}>撤回</button>}
          {item.artifact?.kind === 'assignment' && item.payload && <button className="secondary"
            disabled={busy}
            onClick={() => action(() => openExercise(item.payload!.exercise_id, item.artifact!.id))}>打开练习</button>}
        </div>
      </div>)}
      {!proactiveActions.some(item => item.action_type !== 'send_reminder') && <p className="description">暂无学习建议</p>}
    </section>}
  </>;
}
