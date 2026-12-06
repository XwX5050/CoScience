import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { ChatMessage } from "../src/api/types";
import { MessageBlocks } from "../src/features/chat/Thread";

function assistant(content: ChatMessage["content"], status = "complete"): ChatMessage {
  return {
    id: "msg_assistant",
    seq: 2,
    role: "assistant",
    status,
    run_id: "run_1",
    content,
    used_document_ids: [],
  };
}

describe("chat message states", () => {
  it("shows the conversational waiting label for a casual turn", () => {
    render(
      <MessageBlocks
        message={assistant(
          {
            kind: "answer",
            text: "",
            blocks: [{ type: "run_status", state: "running", label: "正在生成回答" }],
          },
          "streaming",
        )}
      />,
    );

    expect(screen.getByText("正在生成回答")).toBeInTheDocument();
    expect(screen.queryByText("正在检索本地证据并生成回答…")).not.toBeInTheDocument();
  });

  it("renders a failed model reply as an alert with its stable code", () => {
    render(
      <MessageBlocks
        message={assistant(
          {
            kind: "answer",
            text: "模型在输出最终回答前耗尽了输出预算。",
            blocks: [
              {
                type: "error",
                text: "模型在输出最终回答前耗尽了输出预算。",
                code: "MODEL_OUTPUT_TRUNCATED",
                retryable: true,
              },
            ],
            answer_status: "failed",
          },
          "failed",
        )}
      />,
    );

    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("模型在输出最终回答前耗尽了输出预算。");
    expect(alert).toHaveTextContent("MODEL_OUTPUT_TRUNCATED");
  });

  it("renders a completed casual reply as plain text without citation chips", () => {
    render(
      <MessageBlocks
        message={assistant({
          kind: "answer",
          text: "你好！我是 CoScience，可以帮你阅读本地文献。",
          blocks: [{ type: "text", text: "你好！我是 CoScience，可以帮你阅读本地文献。" }],
          answer_status: "answered",
          used_document_ids: [],
        })}
      />,
    );

    expect(screen.getByText("你好！我是 CoScience，可以帮你阅读本地文献。")).toBeInTheDocument();
    expect(screen.queryByText("待核验")).not.toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });
});
