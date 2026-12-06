import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { api } from "../../api/client";
import type { Question } from "../../api/types";
import { EvidenceChip } from "../../components/EvidenceChip";
import { Icon } from "../../components/Icon";
import { useChat } from "../chat/ChatContext";
import { useWorkspace } from "../workspace/WorkspaceLayout";
import { useUiStore } from "../../stores/ui";

const STATUS_LABELS: Record<Question["status"], string> = { open: "未解决", partial: "部分解决", resolved: "已解决" };

export function QuestionsPage() {
  const { project } = useWorkspace();
  const [filter, setFilter] = useState<string>("all");
  const [askingId, setAskingId] = useState<string | null>(null);
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const chat = useChat();
  const pushToast = useUiStore((state) => state.pushToast);

  const questions = useQuery({
    queryKey: ["questions", project.id, filter],
    queryFn: () => api.get<{ items: Question[] }>(`/api/v1/projects/${project.id}/questions${filter === "all" ? "" : `?status=${filter}`}`),
  });
  const update = useMutation({
    mutationFn: ({ id, status }: { id: string; status: Question["status"] }) => api.patch(`/api/v1/questions/${id}`, { status }),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ["questions", project.id] }),
    onError: () => pushToast("更新疑问状态失败", "error"),
  });

  return (
    <div className="stack" style={{ gap: 16 }}>
      <section className="stack" style={{ gap: 10 }}>
        <div>
          <h2 style={{ fontSize: 15 }}>我的疑问</h2>
          <p className="tiny muted" style={{ margin: "3px 0 0" }}>
            只收录与论文内容相关的问题；普通对话保留在左侧项目记录中。
          </p>
        </div>
        <div className="card-quiet row small" style={{ gap: 8 }}>
          <Icon name="info" size={14} />
          <span>无需手动录入；对话中的论文问题会自动出现在这里。</span>
        </div>
        <div className="row" style={{ flexWrap: "wrap" }}>
          {[
            ["all", "全部"],
            ["open", "未解决"],
            ["partial", "部分解决"],
            ["resolved", "已解决"],
          ].map(([value, label]) => (
            <button
              key={value}
              type="button"
              className={`badge ${filter === value ? "badge-accent" : ""}`}
              aria-pressed={filter === value}
              onClick={() => setFilter(value)}
            >
              {label}
            </button>
          ))}
        </div>
        <div className="stack" style={{ gap: 10 }}>
          {(questions.data?.items ?? []).map((question) => (
            <div key={question.id} className="card stack" style={{ gap: 10 }}>
              <div className="row-between">
                <span style={{ fontWeight: 550 }}>{question.body}</span>
                <span className={`badge ${question.status === "resolved" ? "badge-ok" : question.status === "partial" ? "badge-warn" : ""}`}>
                  <span className={`status-dot ${question.status === "resolved" ? "is-ok" : question.status === "partial" ? "is-warn" : "is-accent"}`} aria-hidden="true" />
                  <span>{STATUS_LABELS[question.status]}</span>
                </span>
              </div>
              {question.evidence_ids?.length ? (
                <div className="evidence-row" style={{ marginTop: 0 }} aria-label="疑问引用的证据">
                  {question.evidence_ids.slice(0, 6).map((evidenceId) => (
                    <EvidenceChip key={evidenceId} evidenceId={evidenceId} />
                  ))}
                </div>
              ) : null}
              <div className="row" style={{ flexWrap: "wrap", gap: 6, paddingTop: 6, borderTop: "1px solid var(--border-hairline)" }}>
                {(["open", "partial", "resolved"] as const).map((status) => (
                  <button
                    key={status}
                    type="button"
                    className="btn btn-ghost btn-sm"
                    disabled={question.status === status}
                    onClick={() => update.mutate({ id: question.id, status })}
                  >
                    标记为{STATUS_LABELS[status]}
                  </button>
                ))}
                {question.conversation_id && question.status !== "resolved" ? (
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={chat.running}
                    onClick={async () => {
                      try {
                        await chat.open(question.conversation_id!);
                        navigate("/home");
                        pushToast("已回到原会话，可在下方继续追问", "info");
                      } catch (error) {
                        pushToast(error instanceof Error ? error.message : "无法恢复会话", "error");
                      }
                    }}
                  >
                    <Icon name="message" size={13} />
                    <span>继续追问</span>
                  </button>
                ) : null}
                {question.conversation_id && question.status === "resolved" ? (
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    onClick={async () => {
                      try {
                        await chat.open(question.conversation_id!);
                        navigate("/home");
                        pushToast("已打开原会话（只读回顾）", "info");
                      } catch (error) {
                        pushToast(error instanceof Error ? error.message : "无法恢复会话", "error");
                      }
                    }}
                  >
                    查看回答
                  </button>
                ) : null}
                {question.status !== "resolved" && !question.conversation_id ? (
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    disabled={chat.running || askingId !== null}
                    onClick={async () => {
                      if (askingId) return;
                      setAskingId(question.id);
                      try {
                        await chat.ask(question.body, { projectId: project.id, questionId: question.id });
                        navigate("/home");
                      } catch (error) {
                        pushToast(error instanceof Error ? error.message : "提问失败", "error");
                      } finally {
                        setAskingId(null);
                      }
                    }}
                  >
                    {chat.running || askingId === question.id ? "提问中…" : "向文献包提问"}
                  </button>
                ) : null}
              </div>
            </div>
          ))}
          {!questions.data?.items.length ? (
            <div className="empty-state">当前项目还没有论文疑问。回到对话中提出一个论文内容问题，它会自动记录在这里。</div>
          ) : null}
        </div>
      </section>
    </div>
  );
}
