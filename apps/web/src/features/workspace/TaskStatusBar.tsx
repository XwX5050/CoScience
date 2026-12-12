import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api } from "../../api/client";
import { AiMatrixMark, Icon } from "../../components/Icon";
import { errorGuidance, taskStateInfo } from "../tasks/taskStatus";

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
  const info = taskStateInfo(task.state);
  const guidance = errorGuidance(task.error_code);
  const faulted = ["partial", "failed", "interrupted"].includes(task.state);
  const retained = task.units_completed > 0 ? `已保留 ${task.units_completed}/${task.units_total} 项` : "本轮尚未保留完成结果";
  const label =
    task.state === "running"
      ? `正在进行：${task.units_completed}/${task.units_total}`
      : task.state === "partial"
        ? `部分完成：${retained}`
        : task.state === "failed"
          ? `生成失败：${retained}`
          : task.state === "interrupted"
            ? `已中断：${retained}，可从检查点恢复`
            : info.label;
  const guidanceLine = task.error_code ? `${guidance.title}；${guidance.shortAction}` : info.nextStep;
  const barPercent = task.state === "complete" ? 100 : task.state === "running" ? Math.max(percent, 6) : percent;

  return (
    <div className="card-quiet" style={{ padding: "9px 14px" }} role="status" aria-live="polite">
      <div className="row-between small">
        <span className="row" style={{ gap: 8, flexWrap: "wrap" }}>
          {task.state === "running" ? (
            <AiMatrixMark size={15} thinking />
          ) : (
            <Icon name={task.state === "failed" ? "alert" : "clock"} size={14} />
          )}
          <span className={task.state === "running" ? "ai-shimmer" : undefined}>{label}</span>
          {task.error_code ? (
            <span
              className={task.state === "partial" ? "badge badge-warn" : "badge badge-danger"}
              title={`错误码：${task.error_code}`}
            >
              {guidance.title}
            </span>
          ) : null}
        </span>
        <Link to={`/p/${projectId}/tasks`} className="small">
          {faulted ? "查看原因与恢复" : "任务中心"}
        </Link>
      </div>
      {faulted ? (
        <div className="tiny muted" style={{ marginTop: 4, paddingLeft: 23 }} title={task.error_code ? `错误码：${task.error_code}` : undefined}>
          {guidanceLine}
        </div>
      ) : null}
      <div className="progress" style={{ marginTop: 7 }} aria-hidden="true">
        <span style={{ width: `${barPercent}%` }} />
      </div>
    </div>
  );
}
