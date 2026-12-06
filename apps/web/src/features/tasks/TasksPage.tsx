import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import type { TaskDetail } from "../../api/types";
import { Icon } from "../../components/Icon";
import { useWorkspace } from "../workspace/WorkspaceLayout";

const STATE_LABELS: Record<string, string> = {
  pending: "排队中",
  running: "运行中",
  complete: "完成",
  partial: "部分完成",
  failed: "失败",
  cancelled: "已取消",
  interrupted: "已中断",
};

export function TasksPage() {
  const { project } = useWorkspace();
  const [selected, setSelected] = useState<string | null>(null);
  const queryClient = useQueryClient();
  const tasks = useQuery({
    queryKey: ["tasks", project.id],
    queryFn: () =>
      api.get<{ items: Array<{ id: string; kind: string; state: string; units_completed: number; units_total: number; error_code: string | null; created_at: string | null }> }>(
        `/api/v1/tasks?project_id=${project.id}`,
      ),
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
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ["tasks", project.id] }),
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
                return (
                  <tr key={task.id}>
                    <td>
                      <button type="button" className="btn btn-ghost btn-sm mono" onClick={() => setSelected(task.id)}>
                        {task.id.slice(-8)}
                      </button>
                    </td>
                    <td>{task.kind}</td>
                    <td>
                      <span
                        className={`badge ${
                          task.state === "complete"
                            ? "badge-ok"
                            : task.state === "failed"
                              ? "badge-danger"
                              : task.state === "partial"
                                ? "badge-warn"
                                : ""
                        }`}
                      >
                        {STATE_LABELS[task.state] ?? task.state}
                      </span>
                      {task.error_code ? <div className="tiny mono">{task.error_code}</div> : null}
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
                      ) : ["partial", "failed", "interrupted"].includes(task.state) ? (
                        <button type="button" className="btn btn-sm" onClick={() => resume.mutate(task.id)}>
                          从检查点恢复
                        </button>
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
            <span className="badge">
              {STATE_LABELS[detail.data.state] ?? detail.data.state} · {detail.data.provider_mode}
            </span>
          </div>
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>阶段</th>
                  <th>论文</th>
                  <th>状态</th>
                  <th>尝试</th>
                  <th>错误</th>
                  <th>耗时</th>
                </tr>
              </thead>
              <tbody>
                {detail.data.steps.map((step) => (
                  <tr key={step.id}>
                    <td>{step.stage_label}</td>
                    <td className="mono">{step.paper_no ?? "—"}</td>
                    <td>{STATE_LABELS[step.state] ?? step.state}</td>
                    <td className="mono">{step.attempt}</td>
                    <td className="tiny mono">{step.error_code ?? ""}</td>
                    <td className="tiny mono">
                      {step.started_at && step.finished_at
                        ? `${Math.max(0, Math.round((new Date(step.finished_at).getTime() - new Date(step.started_at).getTime()) / 100) / 10)}s`
                        : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {detail.data.error_message ? <div className="error-block">{detail.data.error_message}</div> : null}
        </section>
      ) : null}
    </div>
  );
}
