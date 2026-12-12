import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import type { TaskDetail } from "../../api/types";
import { Icon } from "../../components/Icon";
import { useWorkspace } from "../workspace/WorkspaceLayout";
import { TaskOutcomePanel } from "./TaskOutcomePanel";
import { errorGuidance, taskStateInfo, type TaskTone } from "./taskStatus";

interface TaskRow {
  id: string;
  kind: string;
  state: string;
  units_completed: number;
  units_total: number;
  error_code: string | null;
  created_at: string | null;
}

function toneBadge(tone: TaskTone): string {
  if (tone === "ok") return "badge badge-ok";
  if (tone === "warn") return "badge badge-warn";
  if (tone === "danger") return "badge badge-danger";
  return "badge";
}

function stepStateBadge(state: string): string {
  const tone = taskStateInfo(state).tone;
  return toneBadge(tone);
}

export function TasksPage() {
  const { project } = useWorkspace();
  const [selected, setSelected] = useState<string | null>(null);
  const queryClient = useQueryClient();
  const tasks = useQuery({
    queryKey: ["tasks", project.id],
    queryFn: () => api.get<{ items: TaskRow[] }>(`/api/v1/tasks?project_id=${project.id}`),
    refetchInterval: 1500,
  });
  const detail = useQuery({
    queryKey: ["task", selected],
    queryFn: () => api.get<TaskDetail>(`/api/v1/tasks/${selected}`),
    enabled: Boolean(selected),
    refetchInterval: 1200,
  });
  const cancel = useMutation({
    mutationFn: (id: string) => api.post(`/api/v1/tasks/${id}/cancel`, {}),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ["tasks", project.id] }),
  });
  const resume = useMutation({
    mutationFn: (id: string) => api.post(`/api/v1/tasks/${id}/resume`, {}),
    onSuccess: (_payload, id) => {
      void queryClient.invalidateQueries({ queryKey: ["tasks", project.id] });
      void queryClient.invalidateQueries({ queryKey: ["task", id] });
    },
  });

  return (
    <div className="stack" style={{ gap: 16 }}>
      <div className="row-between">
        <h2 style={{ fontSize: 16 }}>任务中心</h2>
        <button type="button" className="btn btn-sm" onClick={() => void tasks.refetch()}>
          <Icon name="refresh" size={12} />
          <span>刷新</span>
        </button>
      </div>
      {tasks.data?.items.length ? (
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th>任务</th>
                <th>类型</th>
                <th>状态</th>
                <th>进度</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {tasks.data.items.map((task) => {
                const percent = task.units_total ? Math.round((task.units_completed / task.units_total) * 100) : 0;
                const info = taskStateInfo(task.state);
                const guidance = errorGuidance(task.error_code);
                const faulted = ["partial", "failed", "interrupted"].includes(task.state);
                return (
                  <tr key={task.id}>
                    <td>
                      <button type="button" className="btn btn-ghost btn-sm mono" onClick={() => setSelected(task.id)}>
                        {task.id.slice(-8)}
                      </button>
                    </td>
                    <td>{task.kind}</td>
                    <td>
                      <span className={toneBadge(info.tone)}>{info.label}</span>
                      {task.error_code ? (
                        <details className="tiny" style={{ marginTop: 3 }}>
                          <summary style={{ cursor: "pointer" }}>{guidance.title}</summary>
                          <code>{task.error_code}</code>
                        </details>
                      ) : null}
                    </td>
                    <td style={{ minWidth: 140 }}>
                      <div className="row" style={{ gap: 8 }}>
                        <div className="progress" style={{ width: 72 }} aria-hidden="true">
                          <span style={{ width: `${percent}%` }} />
                        </div>
                        <span className="mono tiny">
                          {task.units_completed}/{task.units_total}
                        </span>
                      </div>
                    </td>
                    <td>
                      {["running", "pending"].includes(task.state) ? (
                        <button type="button" className="btn btn-sm btn-danger" onClick={() => cancel.mutate(task.id)}>
                          取消
                        </button>
                      ) : faulted ? (
                        <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                          <button type="button" className="btn btn-sm" onClick={() => setSelected(task.id)}>
                            查看原因
                          </button>
                          <button
                            type="button"
                            className="btn btn-sm"
                            title="复用仍有效的检查点；失效或依赖阶段会重新运行，并可能产生模型调用"
                            onClick={() => resume.mutate(task.id)}
                          >
                            从检查点恢复
                          </button>
                        </div>
                      ) : (
                        <span className="tiny muted">—</span>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="empty-state">还没有任务。回到概览开始首轮精读。</div>
      )}

      {detail.data ? (
        <section className="card stack" aria-label="任务详情">
          <div className="row-between">
            <h3 style={{ fontSize: 15 }}>任务 {detail.data.id.slice(-8)}</h3>
            <span className={toneBadge(taskStateInfo(detail.data.state).tone)}>
              {taskStateInfo(detail.data.state).label} · {detail.data.provider_mode}
            </span>
          </div>

          <TaskOutcomePanel
            task={detail.data}
            resuming={resume.isPending}
            onResume={() => resume.mutate(detail.data.id)}
          />

          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>阶段</th>
                  <th>论文</th>
                  <th>状态</th>
                  <th>尝试</th>
                  <th>错误说明</th>
                  <th>耗时</th>
                </tr>
              </thead>
              <tbody>
                {detail.data.steps.map((step) => {
                  const guidance = errorGuidance(step.error_code);
                  return (
                    <tr key={step.id}>
                      <td>{step.stage_label}</td>
                      <td className="mono">{step.paper_no ?? "—"}</td>
                      <td>
                        <span className={stepStateBadge(step.state)}>{taskStateInfo(step.state).label}</span>
                        {step.state === "succeeded" ? <span className="tiny muted" style={{ marginLeft: 6 }}>已保留</span> : null}
                      </td>
                      <td className="mono">{step.attempt}</td>
                      <td>
                        {step.error_code ? (
                          <div className="stack" style={{ gap: 2 }}>
                            <span className="small">{step.error_message ?? guidance.explanation}</span>
                            <details className="tiny">
                              <summary style={{ cursor: "pointer" }}>错误码</summary>
                              <code>{step.error_code}</code>
                            </details>
                          </div>
                        ) : (
                          <span className="tiny muted">—</span>
                        )}
                      </td>
                      <td className="tiny mono">
                        {step.started_at && step.finished_at
                          ? `${Math.max(0, Math.round((new Date(step.finished_at).getTime() - new Date(step.started_at).getTime()) / 100) / 10)}s`
                          : "—"}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>
      ) : null}
    </div>
  );
}
