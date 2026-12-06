import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import type { TemplateField, TemplatePatchResult, TemplateSummary } from "../../api/types";
import { Icon } from "../../components/Icon";
import { useUiStore } from "../../stores/ui";
import { useWorkspace } from "../workspace/WorkspaceLayout";

const SOURCES: Array<{ value: string; label: string }> = [
  { value: "body", label: "正文" },
  { value: "table", label: "表格" },
  { value: "figure_caption", label: "图注" },
];
const KEY_PATTERN = /^[a-z][a-z0-9_]{1,39}$/;

function blankField(): TemplateField {
  return { key: "", label: "", source: "body", depends_on: [] };
}

/** Client-side mirror of the server validation so errors surface before saving. */
export function validateDraft(fields: TemplateField[]): string | null {
  const seen = new Set<string>();
  for (const field of fields) {
    if (!KEY_PATTERN.test(field.key.trim())) return `字段 key 非法：${field.key || "（空）"}`;
    if (seen.has(field.key)) return `字段 key 重复：${field.key}`;
    seen.add(field.key);
    if (!field.label.trim()) return `字段 ${field.key} 的 label 不能为空`;
    if (!SOURCES.some((source) => source.value === field.source)) return `字段 ${field.key} 的 source 非法`;
  }
  const keys = new Set(fields.map((field) => field.key));
  for (const field of fields) {
    for (const dep of field.depends_on) {
      if (dep === field.key) return `字段 ${field.key} 的 depends_on 不能引用自身`;
      if (!keys.has(dep)) return `字段 ${field.key} 的 depends_on 引用了不存在的字段：${dep}`;
    }
  }
  const graph = new Map(fields.map((field) => [field.key, field.depends_on]));
  const visiting = new Set<string>();
  const done = new Set<string>();
  const visit = (key: string, trail: string[]): string | null => {
    if (done.has(key)) return null;
    if (visiting.has(key)) {
      const start = trail.indexOf(key);
      return `模板字段依赖成环：${[...trail.slice(start), key].join(" -> ")}`;
    }
    visiting.add(key);
    for (const dep of graph.get(key) ?? []) {
      const problem = visit(dep, [...trail, key]);
      if (problem) return problem;
    }
    visiting.delete(key);
    done.add(key);
    return null;
  };
  for (const key of graph.keys()) {
    const problem = visit(key, []);
    if (problem) return problem;
  }
  return null;
}

export function TemplatePanel({ matrixTemplateId }: { matrixTemplateId?: string | null }) {
  const { project } = useWorkspace();
  const pushToast = useUiStore((state) => state.pushToast);
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState<TemplateField[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  // the template the user edits/reruns with; defaults to the matrix's own
  // template and follows any newer version the user selects or saves.
  const [selectedId, setSelectedId] = useState<string | null>(null);

  const templatesQuery = useQuery({
    queryKey: ["templates", project.id],
    queryFn: () => api.get<{ items: TemplateSummary[] }>(`/api/v1/projects/${project.id}/templates`),
  });
  const templates = templatesQuery.data?.items ?? [];
  const selected = useMemo(() => {
    if (!templates.length) return null;
    const byChoice = templates.find((template) => template.id === selectedId);
    if (byChoice) return byChoice;
    const matched = templates.find((template) => template.id === matrixTemplateId);
    return matched ?? templates[templates.length - 1];
  }, [templates, selectedId, matrixTemplateId]);

  const fields = draft ?? selected?.fields ?? [];

  const save = useMutation({
    mutationFn: (next: TemplateField[]) =>
      api.patch<TemplatePatchResult>(`/api/v1/templates/${selected!.id}`, { fields: next }),
    onSuccess: (result) => {
      setDraft(null);
      setError(null);
      setSelectedId(result.id);
      const affected = [...result.affected.added, ...result.affected.removed, ...result.affected.modified];
      const note = result.changed
        ? `模板已保存（v${result.version}）。受影响字段：${affected.join("、") || "列顺序"}；点击“重跑受影响部分”才会重新提取。`
        : `模板内容未变化（仅版本号 v${result.version}），无需重跑。`;
      pushToast(note, "info");
      void queryClient.invalidateQueries({ queryKey: ["templates", project.id] });
    },
    onError: (cause: Error) => setError(cause.message),
  });

  const rerun = useMutation({
    mutationFn: () => api.post(`/api/v1/projects/${project.id}/analyze`, { template_id: selected!.id }),
    onSuccess: () => {
      pushToast("已开始重跑受影响部分（复用解析，仅重新提取）", "info");
      void queryClient.invalidateQueries({ queryKey: ["project", project.id] });
      void queryClient.invalidateQueries({ queryKey: ["matrix"] });
    },
    onError: () => pushToast("无法启动重跑；请确认论文卡片存在", "error"),
  });

  if (!open) {
    return (
      <button type="button" className="btn btn-sm" onClick={() => setOpen(true)}>
        <Icon name="sliders" size={13} />
        <span>提取模板{selected ? `（${selected.name} v${selected.version}）` : ""}</span>
      </button>
    );
  }

  const update = (index: number, patch: Partial<TemplateField>) => {
    setDraft(fields.map((field, position) => (position === index ? { ...field, ...patch } : field)));
  };
  const move = (index: number, delta: number) => {
    const next = [...fields];
    const target = index + delta;
    if (target < 0 || target >= next.length) return;
    [next[index], next[target]] = [next[target], next[index]];
    setDraft(next);
  };
  const moveToTop = (index: number) => {
    if (index <= 0) return;
    const next = [...fields];
    const [field] = next.splice(index, 1);
    next.unshift(field);
    setDraft(next);
  };
  const remove = (index: number) => setDraft(fields.filter((_, position) => position !== index));
  const add = () => setDraft([...fields, blankField()]);

  const onSave = () => {
    const problem = validateDraft(fields);
    if (problem) {
      setError(problem);
      return;
    }
    setError(null);
    save.mutate(fields);
  };

  return (
    <section className="template-panel stack" aria-label="提取模板编辑">
      <div className="row-between">
        <div>
          <h3 style={{ fontSize: 15, margin: 0 }}>提取模板（驱动卡片字段与矩阵列）</h3>
          <p className="tiny muted" style={{ margin: 0 }}>
            {selected ? `${selected.name} v${selected.version} · ${fields.length} 个字段 · 顺序即矩阵列顺序` : "加载中…"}
          </p>
        </div>
        <button type="button" className="btn btn-ghost btn-sm" onClick={() => { setDraft(null); setError(null); setOpen(false); }}>
          收起
        </button>
      </div>

      <div className="row" style={{ gap: 8 }}>
        <label className="tiny muted" htmlFor="template-select">选择模板</label>
        <select
          id="template-select"
          className="select select-sm"
          style={{ width: "auto", minWidth: 200 }}
          aria-label="选择模板"
          value={selected?.id ?? ""}
          onChange={(event) => {
            setSelectedId(event.target.value || null);
            setDraft(null);
            setError(null);
          }}
        >
          {templates.map((template) => (
            <option key={template.id} value={template.id}>
              {template.name} v{template.version}
            </option>
          ))}
        </select>
      </div>

      <div className="stack" style={{ gap: 8 }} role="list" aria-label="模板字段">
        {fields.map((field, index) => (
          <div key={`template-field-${index}`} className="template-field-row" role="listitem">
            <input
              className="input input-sm"
              aria-label={`字段 ${index + 1} key`}
              value={field.key}
              onChange={(event) => update(index, { key: event.target.value })}
              style={{ width: 145 }}
              placeholder="key（如 intervention）"
            />
            <input
              className="input input-sm"
              aria-label={`字段 ${index + 1} label`}
              value={field.label}
              onChange={(event) => update(index, { label: event.target.value })}
              style={{ width: 130 }}
              placeholder="显示名称"
            />
            <select
              className="select select-sm"
              style={{ width: 96 }}
              aria-label={`字段 ${index + 1} source`}
              value={field.source}
              onChange={(event) => update(index, { source: event.target.value })}
            >
              {SOURCES.map((source) => (
                <option key={source.value} value={source.value}>
                  {source.label}
                </option>
              ))}
            </select>
            <button type="button" className="btn btn-ghost btn-sm" aria-label={`置顶 ${field.key}`} onClick={() => moveToTop(index)}>
              置顶
            </button>
            <button type="button" className="btn btn-ghost btn-sm" aria-label={`上移 ${field.key}`} onClick={() => move(index, -1)}>
              ↑
            </button>
            <button type="button" className="btn btn-ghost btn-sm" aria-label={`下移 ${field.key}`} onClick={() => move(index, 1)}>
              ↓
            </button>
            <button type="button" className="btn btn-ghost btn-sm" aria-label={`移除 ${field.key}`} onClick={() => remove(index)}>
              移除
            </button>
            <select
              multiple
              className="select select-sm"
              aria-label={`字段 ${index + 1} depends_on`}
              value={field.depends_on}
              onChange={(event) => {
                const chosen = Array.from(event.target.selectedOptions).map((option) => option.value);
                update(index, { depends_on: chosen });
              }}
              size={Math.min(3, Math.max(2, fields.length))}
              style={{ width: "auto", minWidth: 118, maxHeight: 72, backgroundImage: "none", paddingRight: 8 }}
              title="按住 Cmd/Ctrl 可多选依赖字段"
            >
              {fields
                .filter((candidate) => candidate.key !== field.key)
                .map((candidate, candidateIndex) => (
                  <option key={`${candidate.key}-${candidateIndex}`} value={candidate.key}>
                    {candidate.key}
                  </option>
                ))}
            </select>
            {field.depends_on.length ? <span className="tiny muted">依赖：{field.depends_on.join("、")}</span> : null}
          </div>
        ))}
      </div>

      <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
        <button type="button" className="btn btn-sm" onClick={add}>
          <Icon name="plus" size={13} />
          <span>添加字段</span>
        </button>
        <button type="button" className="btn btn-sm" onClick={onSave} disabled={!selected || save.isPending}>
          {save.isPending ? "保存中…" : "保存模板（不消耗模型额度）"}
        </button>
        <button type="button" className="btn btn-primary btn-sm" onClick={() => rerun.mutate()} disabled={!selected || rerun.isPending}>
          {rerun.isPending ? "启动中…" : "重跑受影响部分"}
        </button>
      </div>
      {error ? <div className="error-block" role="alert">{"保存被拒绝：" + error}</div> : null}
      <p className="tiny muted" style={{ margin: 0 }}>
        保存模板不会自动调用模型，也不会重新解析 PDF；只有点击“重跑受影响部分”才重新提取受影响字段并重建矩阵列。
      </p>
    </section>
  );
}
