import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api } from "../../api/client";
import { AiMatrixMark, Icon } from "../../components/Icon";

interface TaskRow {
  id: string;
  kind: string;
  state: string;
  units_completed: number;
  units_total: number;
  error_code: string | null;
}

export function TaskStatusBar({ projectId }: { projectId: string }) {
  const tasks = useQuery({
    queryKey: ["tasks", projectId],
    queryFn: () => api.get<{ items: TaskRow[] }>(`/api/v1/tasks?project_id=${projectId}`),
    staleTime: 5_000,
  });
  const active = tasks.data?.items.find((task) => ["pending", "running"].includes(task.state));
  const latest = tasks.data?.items[0];

  if (!active && (!latest || ["complete"].includes(latest.state))) return null;
  const task = active ?? latest!;
  const percent = task.units_total ? Math.round((task.units_completed / task.units_total) * 100) : 0;
  const label =
    task.state === "running"
      ? `正在进行：${task.units_completed}/${task.units_total}`
      : task.state === "partial"
        ? "部分完成（未通过完整验收）"
        : task.state === "failed"
          ? "任务失败"
          : task.state;

  return (
    <div className="card-quiet" style={{ padding: "9px 14px" }} role="status" aria-live="polite">
      <div className="row-between small">
        <span className="row" style={{ gap: 8 }}>
          {task.state === "running" ? (
            <AiMatrixMark size={15} thinking />
          ) : (
            <Icon name={task.state === "failed" ? "alert" : "clock"} size={14} />
          )}
          <span className={task.state === "running" ? "ai-shimmer" : undefined}>{label}</span>
          {task.error_code ? <span className="badge badge-danger">{task.error_code}</span> : null}
        </span>
        <Link to={`/p/${projectId}/tasks`} className="small">
          任务中心
        </Link>
      </div>
      <div className="progress" style={{ marginTop: 7 }} aria-hidden="true">
        <span style={{ width: `${Math.max(percent, task.state === "running" ? 6 : 100)}%` }} />
      </div>
    </div>
  );
}
