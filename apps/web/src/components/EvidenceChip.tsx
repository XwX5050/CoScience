import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import type { EvidenceDetail } from "../api/types";
import { formatPaperLabel } from "../lib/ime";
import { Icon } from "./Icon";

interface Props {
  evidenceId: string;
  label?: string;
  page?: number;
  disableNavigation?: boolean;
}

/**
 * The single citation entry point. Unknown or stale IDs render a non-clickable
 * "引用失效" marker instead of a fabricated link (design doc §5.6).
 */
export function EvidenceChip({ evidenceId, label, page, disableNavigation = false }: Props) {
  const query = useQuery({
    queryKey: ["evidence", evidenceId],
    queryFn: () => api.get<EvidenceDetail>(`/api/v1/evidence/${encodeURIComponent(evidenceId)}`),
    retry: false,
    staleTime: 5 * 60 * 1000,
  });

  if (query.isError || (!query.isLoading && !query.data)) {
    return (
      <span className="chip chip-invalid" title={query.error instanceof Error ? query.error.message : "引用不存在"}>
        引用失效
      </span>
    );
  }
  if (query.isLoading) {
    return <span className="chip chip-invalid">定位中…</span>;
  }
  const evidence = query.data!;
  const text = label ?? formatPaperLabel(evidence.paper_no, page ?? evidence.page_number);
  if (disableNavigation) {
    return (
      <span className="chip chip-static" title={evidence.quote.slice(0, 120)}>
        <Icon name="file-text" size={11} />
        <span>{text}</span>
      </span>
    );
  }
  const href = `/p/${evidence.project_id}/pdf/${evidence.document_id}?page=${evidence.page_index}&evidence=${encodeURIComponent(evidence.id)}`;
  return (
    <Link
      className="chip"
      to={href}
      title={evidence.quote.slice(0, 120)}
      onClick={() => {
        sessionStorage.setItem("coscience.pdf.return", window.location.pathname + window.location.search);
      }}
    >
      <Icon name="file-text" size={11} />
      <span>{text}</span>
    </Link>
  );
}
