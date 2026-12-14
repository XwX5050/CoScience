import { useEffect, useMemo, useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import type { MatrixDetail, MatrixCell } from "../../api/types";
import { EvidenceChip } from "../../components/EvidenceChip";
import { Icon } from "../../components/Icon";
import { useUiStore } from "../../stores/ui";
import { filterDimensions } from "../../lib/matrix";
import { useWorkspace } from "../workspace/WorkspaceLayout";
import { TemplatePanel } from "./TemplatePanel";

const RELATION_LABELS: Record<string, string> = {
  genuine_difference: "真实差异",
  conflict: "直接冲突",
  complementary: "互补",
  consistent: "一致",
  incomparable: "不可比",
  insufficient_evidence: "证据不足",
};

const REVIEW_STATE_LABELS: Record<string, string> = {
  verified: "已核验",
  unverified: "待核验",
  needs_review: "待核验",
};

export function MatrixPage() {
  const { project } = useWorkspace();
  const pushToast = useUiStore((state) => state.pushToast);
  const filter = useUiStore((state) => state.matrixFilter);
  const toggleDimension = useUiStore((state) => state.toggleDimension);
  const clearFilter = useUiStore((state) => state.clearMatrixFilter);
  const inspectorCellId = useUiStore((state) => state.inspectorCellId);
  const openInspector = useUiStore((state) => state.openInspector);
  const closeInspector = useUiStore((state) => state.closeInspector);
  const queryClient = useQueryClient();
  const lastFocus = useRef<HTMLElement | null>(null);

  const matrixQuery = useQuery({
    queryKey: ["matrix", project.matrix?.id],
    queryFn: () => api.get<MatrixDetail>(`/api/v1/matrices/${project.matrix!.id}`),
    enabled: Boolean(project.matrix?.id),
  });

  const build = useMutation({
    mutationFn: () => api.post(`/api/v1/projects/${project.id}/matrix`, {}),
    onSuccess: () => {
      pushToast("已开始生成观点矩阵", "info");
      void queryClient.invalidateQueries({ queryKey: ["project", project.id] });
    },
    onError: () => pushToast("无法生成矩阵；请确认已有论文卡片", "error"),
  });

  const verify = useMutation({
    mutationFn: (cellId: string) => api.post(`/api/v1/matrix-cells/${cellId}/verify`, { review_state: "verified", reason: "人工核验" }),
    onSuccess: () => {
      pushToast("已记录人工核验", "success");
      void queryClient.invalidateQueries({ queryKey: ["matrix", project.matrix?.id] });
    },
  });

  const matrix = matrixQuery.data;
  const dimensions = useMemo(() => matrix?.dimensions ?? [], [matrix]);
  const visibleDimensions = useMemo(() => filterDimensions(dimensions, filter), [dimensions, filter]);
  const cellMap = useMemo(() => {
    const map = new Map<string, MatrixCell>();
    matrix?.cells.forEach((cell) => map.set(`${cell.document_id}:${cell.dimension_key}`, cell));
    return map;
  }, [matrix]);

  useEffect(() => {
    if (!inspectorCellId) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        closeInspector();
        lastFocus.current?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [inspectorCellId, closeInspector]);

  if (!project.matrix) {
    return (
      <div className="stack">
        <TemplatePanel matrixTemplateId={null} />
        <div className="empty-state stack" style={{ alignItems: "center" }}>
          <p style={{ margin: 0 }}>尚未生成观点矩阵</p>
          <button type="button" className="btn btn-primary" onClick={() => build.mutate()} disabled={build.isPending}>
            <Icon name="grid" size={14} />
            <span>{build.isPending ? "启动中…" : "生成观点矩阵"}</span>
          </button>
        </div>
      </div>
    );
  }

  if (matrixQuery.isLoading || !matrix) {
    return <div className="empty-state">正在读取矩阵…</div>;
  }

  const inspectorCell = matrix.cells.find((cell) => cell.id === inspectorCellId) ?? null;
  const inspectorDocument = matrix.documents.find((document) => document.id === inspectorCell?.document_id);

  return (
    <div className="stack" style={{ gap: 24 }}>
      <div className="row-between" style={{ flexWrap: "wrap" }}>
        <div className="stack" style={{ gap: 3 }}>
          <h2 style={{ fontSize: 16 }}>跨文献观点矩阵</h2>
          <p className="tiny muted" style={{ margin: 0 }}>
            {matrix.documents.length} 篇 · {matrix.dimensions.length} 维度 ·{" "}
            {matrix.status === "complete" ? "完整" : "部分（未通过完整验收）"} · 产物版本 v{matrix.artifact_version}
            {matrix.template_name ? ` · ${matrix.template_name} v${matrix.template_version}` : ""}
          </p>
        </div>
        <div className="row" style={{ flexWrap: "wrap" }}>
          <TemplatePanel matrixTemplateId={matrix.template_id} />
          <span className="badge badge-accent">{matrix.provider_mode === "mock" ? "Mock 产物" : matrix.provider_mode}</span>
          <button type="button" className="btn btn-sm" onClick={() => build.mutate()}>
            <Icon name="refresh" size={12} />
            <span>重新生成</span>
          </button>
        </div>
      </div>

      <div className="matrix-toolbar" role="group" aria-label="维度筛选">
        {dimensions.map((dimension) => (
          <button
            key={dimension.key}
            type="button"
            className={`badge ${filter.includes(dimension.key) ? "badge-accent" : ""}`}
            aria-pressed={filter.includes(dimension.key)}
            onClick={() => toggleDimension(dimension.key)}
          >
            {dimension.label}
          </button>
        ))}
        {filter.length ? (
          <button type="button" className="btn btn-ghost btn-sm" onClick={clearFilter}>
            清除筛选
          </button>
        ) : null}
        <span className="tiny muted" aria-live="polite" style={{ marginLeft: 4 }}>
          当前显示 {visibleDimensions.length}/{dimensions.length} 个维度
        </span>
      </div>

      <div className="matrix-scroll">
        <table className="matrix-table">
          <caption className="sr-only">按论文列、比较维度行的观点矩阵；单元格可打开证据检查器。</caption>
          <thead>
            <tr>
              <th scope="col">比较维度</th>
              {matrix.documents.map((document) => (
                <th key={document.id} scope="col" title={document.title}>
                  <div className="matrix-col-head">
                    <span className="paper-no">{document.paper_no}</span>
                    {document.title ? <span className="matrix-col-title">{document.title}</span> : null}
                  </div>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {visibleDimensions.map((dimension) => (
              <tr key={dimension.key}>
                <th scope="row">{dimension.label}</th>
                {matrix.documents.map((document) => {
                  const cell = cellMap.get(`${document.id}:${dimension.key}`);
                  const empty = !cell || cell.stance !== "reported";
                  const selected = Boolean(cell && inspectorCellId === cell.id);
                  const verified = cell?.review_state === "verified";
                  return (
                    <td
                      key={document.id}
                      className={`matrix-cell${empty ? " empty" : ""}${selected ? " is-selected" : ""}`}
                      tabIndex={0}
                      role="button"
                      aria-label={`${document.paper_no} ${dimension.label}：${cell?.text ? cell.text.slice(0, 30) : "未报告"}`}
                      onClick={(event) => {
                        if (!cell) return;
                        lastFocus.current = event.currentTarget;
                        openInspector(cell.id);
                      }}
                      onKeyDown={(event) => {
                        if (!cell) return;
                        if (event.key === "Enter" || event.key === " ") {
                          event.preventDefault();
                          lastFocus.current = event.currentTarget;
                          openInspector(cell.id);
                        }
                      }}
                    >
                      {cell?.text ? cell.text : cell?.stance === "not_reported" ? "未报告" : "证据不足"}
                      <span className="cell-stance">
                        {cell ? (
                          <>
                            <span className={`status-dot ${verified ? "is-ok" : ""}`} aria-hidden="true" />
                            <span>
                              {cell.evidence_count} 条证据 · {REVIEW_STATE_LABELS[cell.review_state] ?? cell.review_state}
                            </span>
                            <span className="sr-only">
                              {cell.stance} {cell.review_state}
                            </span>
                          </>
                        ) : (
                          "无单元格"
                        )}
                      </span>
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {inspectorCell ? (
        <section className="inspector" aria-label="单元格证据检查器">
          <div className="inspector-inner stack">
            <div className="row-between" style={{ flexWrap: "wrap" }}>
              <h3 style={{ fontSize: 14 }}>
                {inspectorDocument?.paper_no} ·{" "}
                {matrix.dimensions.find((dimension) => dimension.key === inspectorCell.dimension_key)?.label}
              </h3>
              <div className="row">
                <button type="button" className="btn btn-primary btn-sm" onClick={() => verify.mutate(inspectorCell.id)}>
                  <Icon name="check" size={13} />
                  <span>人工核验</span>
                </button>
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  onClick={() => {
                    closeInspector();
                    lastFocus.current?.focus();
                  }}
                >
                  关闭（Esc）
                </button>
              </div>
            </div>
            <p style={{ margin: 0 }}>{inspectorCell.text || "该维度未报告；已记录否定检索范围。"}</p>
            <div className="evidence-row" style={{ marginTop: 2 }}>
              {inspectorCell.evidence_ids.map((evidenceId) => (
                <EvidenceChip key={evidenceId} evidenceId={evidenceId} />
              ))}
              <span className="badge">{inspectorCell.stance}</span>
              <span className={`badge ${inspectorCell.review_state === "verified" ? "badge-ok" : ""}`}>
                {REVIEW_STATE_LABELS[inspectorCell.review_state] ?? inspectorCell.review_state}
              </span>
            </div>
          </div>
        </section>
      ) : null}

      <section aria-label="观点差异组" className="stack">
        <div className="row-between" style={{ flexWrap: "wrap" }}>
          <h3 style={{ fontSize: 15 }}>观点差异组（{matrix.difference_groups.length} 组）</h3>
          {matrix.difference_groups.filter((group) => ["genuine_difference", "conflict"].includes(group.relation)).length < 2 ? (
            <span className="badge badge-warn" title="示例文献包的验收要求；不会为了凑数而伪造冲突">
              示例包差异验收未满足（需要至少 2 组真实差异）
            </span>
          ) : (
            <span className="badge badge-ok">
              <Icon name="check-circle" size={12} />
              <span>示例包差异验收已满足</span>
            </span>
          )}
        </div>
        {matrix.difference_groups.length ? (
          <div className="diff-list">
            {matrix.difference_groups.map((group) => (
              <article key={group.id} className="diff-card" data-relation={group.relation}>
                <div className="row-between" style={{ flexWrap: "wrap" }}>
                  <strong className="row" style={{ gap: 6 }}>
                    <Icon name="compare" size={13} />
                    <span>
                      {(matrix.dimensions.find((dimension) => dimension.key === group.dimension_key)?.label ?? group.dimension_key)} ·{" "}
                      {RELATION_LABELS[group.relation] ?? group.relation}
                    </span>
                  </strong>
                  <span className="badge badge-warn">{group.comparability}</span>
                </div>
                <p className="small muted" style={{ margin: "6px 0" }}>
                  {group.rationale}
                </p>
                <div className="diff-sides">
                  {group.sides.map((side) => {
                    const document = matrix.documents.find((item) => item.id === side.document_id);
                    return (
                      <div key={`${group.id}-${side.side}`} className="diff-side">
                        <div className="paper-no">{document?.paper_no}</div>
                        <p style={{ margin: "4px 0" }}>{side.position}</p>
                        <div className="evidence-row" style={{ marginTop: 4 }}>
                          {side.evidence_ids.map((evidenceId) => (
                            <EvidenceChip key={evidenceId} evidenceId={evidenceId} />
                          ))}
                        </div>
                      </div>
                    );
                  })}
                </div>
              </article>
            ))}
          </div>
        ) : (
          <div className="empty-state">暂无观点差异组</div>
        )}
      </section>
    </div>
  );
}
