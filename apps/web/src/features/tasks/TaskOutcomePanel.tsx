import type { TaskDetail, TaskStep } from "../../api/types";
import { Icon } from "../../components/Icon";
import {
  errorGuidance,
  isActionableFailureStep,
  safeErrorDetail,
  stepLabel,
  taskStateInfo,
  type TaskTone,
} from "./taskStatus";

function toneBadge(tone: TaskTone): string {
  if (tone === "ok") return "badge badge-ok";
  if (tone === "warn") return "badge badge-warn";
  if (tone === "danger") return "badge badge-danger";
  return "badge";
}

function retainedText(task: TaskDetail, completed: TaskStep[]): string {
  if (task.state === "complete") return "全部阶段结果已保存。";
  if (!completed.length) {
    return task.state === "pending" || task.state === "running"
      ? "尚无已完成的阶段。"
      : "本轮没有可复用的已完成检查点；恢复会执行未完成阶段，并可能产生模型调用。";
  }
  const shown = completed.slice(0, 4).map(stepLabel);
  const suffix = completed.length > shown.length ? ` 等 ${completed.length} 个阶段` : "";
  return `已保留 ${shown.join("、")}${suffix}；恢复时会复用仍有效的检查点。`;
}

export function TaskOutcomePanel({
  task,
  onResume,
  resuming = false,
}: {
  task: TaskDetail;
  onResume?: () => void;
  resuming?: boolean;
}) {
  const info = taskStateInfo(task.state);
  const completed = task.steps.filter((step) => step.state === "succeeded");
  const failed = task.steps.filter((step) => isActionableFailureStep(task.state, step));
  const showTaskLevelFailure =
    Boolean(task.error_code) && failed.length === 0 && !["complete", "pending", "running", "cancelled"].includes(task.state);
  const retained = retainedText(task, completed);

  return (
    <section className="stack" aria-label="任务结果" style={{ gap: 10 }}>
      <div className="row-between" style={{ alignItems: "flex-start", gap: 12 }}>
        <div className="stack" style={{ gap: 4 }}>
          <span className="row" style={{ gap: 8 }}>
            <span className={toneBadge(info.tone)}>{info.label}</span>
            <strong style={{ fontSize: 13.5 }}>{info.summary}</strong>
          </span>
          <span className="small" style={{ color: "var(--ink-secondary)" }}>
            {info.explanation}
          </span>
        </div>
        {task.units_total > 0 ? (
          <span className="tiny mono muted" style={{ whiteSpace: "nowrap" }}>
            已完成 {task.units_completed}/{task.units_total} 项
          </span>
        ) : null}
      </div>

      {task.error_message ? (
        <div className="notice" role="note">
          <span className="tiny muted">任务说明</span>
          <span className="small">{task.error_message}</span>
        </div>
      ) : null}

      <div className="row" style={{ gap: 8, alignItems: "flex-start" }}>
        <Icon name="check-circle" size={14} />
        <span className="small">
          <strong>保留内容：</strong>
          {retained}
        </span>
      </div>

      <div className="row" style={{ gap: 8, alignItems: "flex-start" }}>
        <Icon name="arrow-right" size={14} />
        <span className="small">
          <strong>下一步：</strong>
          {info.nextStep}
        </span>
      </div>

      {failed.length || showTaskLevelFailure ? (
        <section className="stack" aria-label="未完成阶段与恢复动作" style={{ gap: 8, marginTop: 2 }}>
          <h4 style={{ margin: 0, fontSize: 13 }}>未完成阶段与下一步</h4>
          {failed.map((step) => (
            <FailureStepCard key={step.id} step={step} />
          ))}
          {showTaskLevelFailure ? (
            <TaskLevelFailure errorCode={task.error_code} errorMessage={task.error_message} />
          ) : null}
        </section>
      ) : null}

      {onResume && info.canResume ? (
        <div className="stack" style={{ gap: 6 }}>
          <div className="notice" role="note" aria-label="恢复说明">
            <span className="small">
              <strong>恢复说明：</strong>
              只复用仍有效的检查点。解析器、模型或研究画像变化、显式 reprocess、检查点失效或依赖阶段变化时，相关阶段会重新运行，并可能产生模型调用。
            </span>
          </div>
          <div className="row-between" style={{ gap: 12, flexWrap: "wrap" }}>
            <span className="tiny muted">恢复前会校验检查点是否仍有效。</span>
            <button type="button" className="btn btn-sm" onClick={onResume} disabled={resuming}>
              <Icon name="refresh" size={12} />
              <span>{resuming ? "恢复中…" : "从检查点恢复（复用仍有效的检查点）"}</span>
            </button>
          </div>
        </div>
      ) : null}
    </section>
  );
}

function FailureStepCard({ step }: { step: TaskStep }) {
  const guidance = errorGuidance(step.error_code);
  const detail = safeErrorDetail(step.detail);
  const stateLabel = taskStateInfo(step.state).label;
  return (
    <article
      className="card-quiet stack"
      aria-label={`${stepLabel(step)} ${stateLabel}`}
      style={{ padding: "10px 12px", gap: 6 }}
    >
      <div className="row-between" style={{ alignItems: "flex-start", gap: 8 }}>
        <span className="row" style={{ gap: 6, flexWrap: "wrap" }}>
          <span className={toneBadge(taskStateInfo(step.state).tone)}>{stateLabel}</span>
          <strong>{step.stage_label}</strong>
          {step.paper_no ? <span className="mono">论文 {step.paper_no}</span> : <span className="tiny muted">项目级阶段</span>}
          <span className="tiny muted">{guidance.title}</span>
        </span>
        <span className="tiny muted" style={{ whiteSpace: "nowrap" }}>
          第 {step.attempt} 次尝试
        </span>
      </div>
      <div className="small">{step.error_message ?? guidance.explanation}</div>
      <div className="notice">
        <span className="small">
          <strong>下一步：</strong>
          {guidance.action}
        </span>
      </div>
      <details className="tiny">
        <summary style={{ cursor: "pointer" }}>技术错误码与详情</summary>
        <div className="stack" style={{ gap: 4, marginTop: 6 }}>
          <div className="row" style={{ gap: 6 }}>
            <span className="muted">错误码</span>
            <code>{step.error_code ?? "未提供"}</code>
          </div>
          {detail.length ? (
            <dl className="row" style={{ flexWrap: "wrap", gap: "4px 12px", margin: 0 }}>
              {detail.map((entry) =>
                entry.items ? (
                  <div key={entry.key} className="stack" style={{ flexBasis: "100%", gap: 2 }}>
                    <dt className="muted">{entry.label}</dt>
                    <dd className="stack" style={{ margin: 0, gap: 2 }}>
                      <span className="mono">{entry.value}</span>
                      {entry.items.length ? (
                        <ul aria-label={`${entry.label}摘要`} style={{ margin: 0, paddingLeft: 16 }}>
                          {entry.items.map((item, index) => (
                            <li key={index} className="mono">
                              {item}
                            </li>
                          ))}
                        </ul>
                      ) : (
                        <span className="muted">明细无法安全展示。</span>
                      )}
                      {entry.remaining ? <span className="muted">另有 {entry.remaining} 项未展示。</span> : null}
                    </dd>
                  </div>
                ) : (
                  <div key={entry.key} className="row" style={{ gap: 4 }}>
                    <dt className="muted">{entry.label}</dt>
                    <dd className="mono" style={{ margin: 0 }}>
                      {entry.value}
                    </dd>
                  </div>
                ),
              )}
            </dl>
          ) : (
            <span className="muted">没有额外细节；未在白名单内的字段不会显示。</span>
          )}
        </div>
      </details>
    </article>
  );
}

function TaskLevelFailure({ errorCode, errorMessage }: { errorCode: string | null; errorMessage: string | null }) {
  const guidance = errorGuidance(errorCode);
  return (
    <article className="card-quiet stack" aria-label="任务级失败" style={{ padding: "10px 12px", gap: 6 }}>
      <div className="row" style={{ gap: 6 }}>
        <span className="badge badge-danger">失败</span>
        <strong>任务级错误</strong>
        <span className="tiny muted">{guidance.title}</span>
      </div>
      <div className="small">{errorMessage ?? guidance.explanation}</div>
      <div className="notice">
        <span className="small">
          <strong>下一步：</strong>
          {guidance.action}
        </span>
      </div>
      <details className="tiny">
        <summary style={{ cursor: "pointer" }}>技术错误码</summary>
        <code>{errorCode ?? "未提供"}</code>
      </details>
    </article>
  );
}
