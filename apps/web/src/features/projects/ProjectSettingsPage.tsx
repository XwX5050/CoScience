import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api } from "../../api/client";
import type { DocumentSummary } from "../../api/types";
import { Icon } from "../../components/Icon";
import { useUiStore } from "../../stores/ui";
import { useWorkspace } from "../workspace/WorkspaceLayout";

interface PatchResponse {
  project_id: string;
  changed: string[];
  invalidated_cards: number;
  impact: { invalidated: string[]; preserved: string[] };
}

export function ProjectSettingsPage() {
  const { project } = useWorkspace();
  const queryClient = useQueryClient();
  const pushToast = useUiStore((state) => state.pushToast);
  const [form, setForm] = useState({
    name: project.name,
    research_direction: project.research_direction,
    research_question: project.research_question,
    purpose: project.purpose,
  });
  const [message, setMessage] = useState<string | null>(null);

  useEffect(() => {
    setForm({
      name: project.name,
      research_direction: project.research_direction,
      research_question: project.research_question,
      purpose: project.purpose,
    });
  }, [project.id, project.name, project.research_direction, project.research_question, project.purpose]);

  const archived = useQuery({
    queryKey: ["documents", project.id, "all"],
    queryFn: () => api.get<{ items: DocumentSummary[] }>(`/api/v1/projects/${project.id}/documents?include_deleted=true`),
  });

  const save = useMutation({
    mutationFn: () => api.patch<PatchResponse>(`/api/v1/projects/${project.id}`, form),
    onSuccess: (result) => {
      setMessage(
        result.invalidated_cards
          ? `已保存。${result.invalidated_cards} 张论文卡片、矩阵与研究材料已标为待更新；解析文本与用户数据保留。`
          : "已保存。",
      );
      void queryClient.invalidateQueries({ queryKey: ["project", project.id] });
      void queryClient.invalidateQueries({ queryKey: ["documents", project.id] });
      void queryClient.invalidateQueries({ queryKey: ["bootstrap"] });
      pushToast("项目信息已保存", "success");
    },
    onError: (error) => pushToast(error instanceof Error ? error.message : "保存失败", "error"),
  });

  const restore = useMutation({
    mutationFn: (documentId: string) => api.post(`/api/v1/documents/${documentId}/restore`, {}),
    onSuccess: () => {
      pushToast("文献已恢复", "success");
      void queryClient.invalidateQueries({ queryKey: ["project", project.id] });
      void queryClient.invalidateQueries({ queryKey: ["documents", project.id] });
    },
    onError: () => pushToast("恢复失败", "error"),
  });

  const deleted = (archived.data?.items ?? []).filter((item) => item.deleted);

  return (
    <div className="surface stack" style={{ gap: 18 }}>
      <div className="row-between">
        <h2 style={{ fontSize: 16 }}>项目设置</h2>
        <Link className="btn btn-sm" to={`/p/${project.id}/overview`}>
          <Icon name="arrow-left" size={13} />
          <span>返回概览</span>
        </Link>
      </div>
      {message ? <div className="notice" role="status">{message}</div> : null}
      <section className="card stack" aria-label="项目信息">
        <label className="stack" style={{ gap: 5 }}>
          <span className="small">项目名称</span>
          <input className="input" aria-label="项目名称" value={form.name} onChange={(event) => setForm({ ...form, name: event.target.value })} />
        </label>
        <label className="stack" style={{ gap: 5 }}>
          <span className="small">研究方向</span>
          <input className="input" aria-label="研究方向" value={form.research_direction} onChange={(event) => setForm({ ...form, research_direction: event.target.value })} />
        </label>
        <label className="stack" style={{ gap: 5 }}>
          <span className="small">研究问题</span>
          <input className="input" aria-label="研究问题" value={form.research_question} onChange={(event) => setForm({ ...form, research_question: event.target.value })} />
        </label>
        <label className="stack" style={{ gap: 5 }}>
          <span className="small">用途</span>
          <textarea className="textarea" aria-label="用途" rows={2} value={form.purpose} onChange={(event) => setForm({ ...form, purpose: event.target.value })} />
        </label>
        <div className="row" style={{ flexWrap: "wrap" }}>
          <button type="button" className="btn btn-primary" onClick={() => save.mutate()} disabled={save.isPending || !form.name.trim()}>
            {save.isPending ? "保存中…" : "保存项目信息"}
          </button>
          <span className="tiny muted">研究方向/问题/用途变化会使卡片、矩阵和材料失效，但不会删除历史或重新解析 PDF。</span>
        </div>
      </section>

      <section className="card stack" aria-label="已归档文献">
        <h3 style={{ fontSize: 15 }}>已归档文献</h3>
        {deleted.length ? (
          deleted.map((document) => (
            <div key={document.id} className="row-between">
              <span className="small">
                <span className="paper-no" style={{ marginRight: 6 }}>{document.paper_no}</span>
                {document.title}
              </span>
              <button type="button" className="btn btn-sm" onClick={() => restore.mutate(document.id)}>恢复</button>
            </div>
          ))
        ) : (
          <p className="small muted" style={{ margin: 0 }}>没有已归档文献。</p>
        )}
      </section>
    </div>
  );
}
