import { Icon } from './Icons';

export type Exercise = { exercise_id: string; summary?: string; question?: string; knowledge_ids: string[]; difficulty: string };
export type Assignment = { assignment_id: string; title?: string; exercise_ids: string[]; completed_count: number; total_count: number; status: string };
export type Mistake = { mistake_id: string; summary: string; knowledge_ids: string[]; error_pattern: string };
export type Task = { task_id: string; title?: string; date: string; minutes: number; type: string; status: string; version: number };
export type Mastery = { knowledge_id: string; score: number | null; sample_count: number };
export type Profile = { student_id: string; grade?: string; goal?: string; mastery?: Mastery[]; state_version: number; daily_available_minutes?: number | null };
export type Progress = { due_count: number; completed_count: number; completion_rate: number | null; overdue_count: number; mastery_note: string };
export type Health = { model_configured: boolean; embedding_provider: string };

export type PageProps = {
  token: string;
  active: boolean;
  busy: boolean;
  action: (fn: () => Promise<void>) => Promise<void>;
  refresh: () => Promise<void>;
};
export type OpenExercise = (exerciseId: string, assignmentId?: string | null) => Promise<void>;

export const knowledge: Record<string, string> = { K01: '函数定义域', K02: '函数值与解析式', K03: '不等式求解', K04: '函数单调性', K05: '函数奇偶性', K06: '二次函数最值' };

export function Empty({ icon, text, sub }: { icon: 'chart' | 'book' | 'notes' | 'calendar'; text: string; sub: string }) { return <div className="empty"><Icon name={icon} size={26}/><h3>{text}</h3><p>{sub}</p></div>; }

export function TaskRow({ task }: { task: Task }) { return <div className="task">
    <span className={task.status === 'completed' ? 'task-check complete' : 'task-check'}>
      {task.status === 'completed' ? <Icon name="check" size={15}/> : ''}
    </span>
    <div><h3>{task.title || task.task_id}</h3><p>{task.date} · {task.minutes} 分钟</p></div>
    <span className="subtle">
      {task.status === 'completed' ? '已完成' : task.status === 'overdue' ? '已逾期' : task.status === 'cancelled' ? '已取消' : '待完成'}
    </span>
  </div>; }
