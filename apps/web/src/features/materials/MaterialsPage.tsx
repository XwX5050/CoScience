import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../../api/client";
import { EvidenceChip } from "../../components/EvidenceChip";
import { Icon } from "../../components/Icon";
import { useWorkspace } from "../workspace/WorkspaceLayout";
import { useHealthStore } from "../../stores/health";

interface MaterialsResponse {
  artifact_id?: string;
  reused?: boolean;
  document_count: number;
  provider_mode: string;
  content: {
    cards: Array<{
      document_id: string;
      paper_no: string;
      relevance_level?: string;
      relevance?: string;
      usable_content: Array<{ text: string; evidence_ids: string[] }>;
      purpose: string;
      boundary: string;
      deep_read: string;
    }>;
    summary: { text: string; evidence_ids: string[] };
    challenges?: Array<{ text: string; evidence_ids: string[] }>;
  };
}

const RELEVANCE_META: Record<string, { label: string; hint: string; badge: string }> = {
  high: { label: "高相关", hint: "该文献直接回答当前研究问题", badge: "badge badge-accent" },
  medium: { label: "中等相关", hint: "该文献提供部分直接相关的证据", badge: "badge" },
  low: { label: "低相关", hint: "该文献仅提供背景或边缘证据", badge: "badge" },
  unrated: { label: "未评级", hint: "模型未给出相关度等级", badge: "badge" },
};

const UNRATED_RELEVANCE = RELEVANCE_META.unrated;

function relevanceMeta(level: string | undefined) {
  return (level && RELEVANCE_META[level]) || UNRATED_RELEVANCE;
}

export function MaterialsPage() {
  const { project } = useWorkspace();
  const [params] = useSearchParams();
  const degraded = useHealthStore((state) => state.degraded);
  const [result, setResult] = useState<MaterialsResponse | null>(null);
  // run=1 means the USER explicitly started this workflow from another page.
  // StrictMode double-mount must not fire the POST twice, so guard by ref.
  const startedWorkflow = useRef(false);

  // restore the locally cached materials on open; a 404 is the not-generated
  // empty state, not a service error, and never triggers a POST by itself.
  const currentQuery = useQuery({
    queryKey: ["materials-current", project.id],
    queryFn: () => api.get<MaterialsResponse>(`/api/v1/projects/${project.id}/materials/current`),
    retry: false,
  });
  useEffect(() => {
    if (currentQuery.data && !result) setResult(currentQuery.data);
  }, [currentQuery.data, result]);

  const generate = useMutation({
    // identical valid inputs are reused server-side; the response tells which.
    mutationFn: () => api.post<MaterialsResponse>(`/api/v1/projects/${project.id}/materials`, {}),
    onSuccess: (data) => setResult(data),
  });

  useEffect(() => {
    if (params.get("run") === "1" && !result && !startedWorkflow.current && !generate.isPending) {
      startedWorkflow.current = true;
      generate.mutate();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [params]);

  const currentError = (currentQuery.error as { status?: number } | null)?.status === 404 ? null : currentQuery.error;
  const restored = Boolean(currentQuery.data && result?.artifact_id === currentQuery.data.artifact_id);

  return (
    <div className="stack" style={{ gap: 18 }}>
      <div className="row-between" style={{ flexWrap: "wrap" }}>
        <div>
          <h2 style={{ fontSize: 16 }}>研究导向提炼</h2>
          <p className="tiny muted" style={{ margin: "4px 0 0" }}>
            需要研究方向：{project.research_direction || "（未填写）"}{" "}
            <Link to={`/p/${project.id}/settings`}>编辑项目信息</Link>
            {" · "}输出单篇可用内容与跨文献汇总
            {restored ? " · 已从本地恢复（相同输入自动复用，未重新调用模型）" : ""}
          </p>
        </div>
        <button type="button" className="btn btn-primary btn-sm" onClick={() => generate.mutate()} disabled={degraded || generate.isPending}>
          <Icon name="sparkles" size={14} />
          <span>{generate.isPending ? "提炼中…" : "生成研究材料"}</span>
        </button>
      </div>

      {generate.error ? <div className="error-block" role="alert">{generate.error instanceof Error ? generate.error.message : "生成失败"}</div> : null}
      {currentError ? <div className="error-block" role="alert">{currentError instanceof Error ? currentError.message : "本地材料读取失败"}</div> : null}

      {result ? (
        <div className="stack" style={{ gap: 16 }}>
          <div className="card stack" style={{ gap: 10 }}>
            <div className="row-between" style={{ flexWrap: "wrap" }}>
              <strong className="small">跨文献汇总</strong>
              <span className="badge badge-accent">{result.provider_mode === "mock" ? "Mock 产物" : result.provider_mode}</span>
            </div>
            <p className="small" style={{ margin: 0, lineHeight: 1.68 }}>{result.content.summary.text}</p>
            <div className="evidence-row" style={{ marginTop: 2 }}>
              {result.content.summary.evidence_ids.map((evidenceId) => (
                <EvidenceChip key={evidenceId} evidenceId={evidenceId} />
              ))}
            </div>
          </div>

          <div className="field-grid">
            {result.content.cards.map((card) => {
              const relevance = relevanceMeta(card.relevance_level);
              return (
                <article key={card.document_id} className="field-card stack" style={{ gap: 10 }}>
                  <div className="row-between">
                    <span className="paper-no">{card.paper_no}</span>
                    <span className={relevance.badge} title={relevance.hint}>
                      {relevance.label}
                    </span>
                  </div>
                  {card.relevance ? <div className="small muted">理由：{card.relevance}</div> : null}
                  {card.usable_content.map((item, index) => (
                    <div key={index} className="stack" style={{ gap: 4 }}>
                      <span className="small">{item.text}</span>
                      <div className="evidence-row" style={{ marginTop: 2 }}>
                        {item.evidence_ids.map((evidenceId) => (
                          <EvidenceChip key={evidenceId} evidenceId={evidenceId} />
                        ))}
                      </div>
                    </div>
                  ))}
                  <div className="stack tiny muted" style={{ gap: 4, paddingTop: 8, borderTop: "1px solid var(--border-subtle)" }}>
                    <div>用途：{card.purpose}</div>
                    <div>使用边界：{card.boundary}</div>
                    <div>深读建议：{card.deep_read}</div>
                  </div>
                </article>
              );
            })}
          </div>
          {result.content.challenges?.length ? (
            <div className="notice">
              <strong>挑战你设想的证据：</strong>
              {result.content.challenges.map((challenge, index) => (
                <div key={index}>{challenge.text}</div>
              ))}
            </div>
          ) : null}
        </div>
      ) : (
        <div className="empty-state">
          {currentQuery.isLoading
            ? "正在读取本地研究材料…"
            : currentError
              ? "暂时无法读取本地研究材料，请稍后重试。"
              : "研究材料尚未生成。点击上方按钮后，会同时给出相关度等级与理由、可用内容、用途、原文证据与使用边界。"}
        </div>
      )}
    </div>
  );
}
