import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { Composer } from "../src/components/Composer";

function renderComposer() {
  const onSend = vi.fn();
  const onChange = vi.fn();
  const Wrapper = () => (
    <Composer value="P2 的样本量是多少？" onChange={onChange} onSend={onSend} />
  );
  render(<Wrapper />);
  return { onSend, input: screen.getByLabelText("向 CoScience 提问或粘贴研究任务") as HTMLTextAreaElement };
}

describe("Composer", () => {
  it("does not send while IME composition is active, then sends on the next Enter", async () => {
    const { onSend, input } = renderComposer();
    fireEvent.compositionStart(input);
    fireEvent.keyDown(input, { key: "Enter", isComposing: true });
    expect(onSend).not.toHaveBeenCalled();
    fireEvent.compositionEnd(input);
    await userEvent.type(input, "{Enter}");
    expect(onSend).toHaveBeenCalledTimes(1);
  });

  it("keeps Shift+Enter as a newline", () => {
    const { onSend, input } = renderComposer();
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(onSend).not.toHaveBeenCalled();
  });

  it("prevents editing and sending while the conversation is not ready", () => {
    const onSend = vi.fn();
    render(<Composer value="论文问题" onChange={vi.fn()} onSend={onSend} disabled />);
    expect(screen.getByLabelText("向 CoScience 提问或粘贴研究任务")).toBeDisabled();
    expect(screen.getByRole("button", { name: "发送" })).toBeDisabled();
    expect(onSend).not.toHaveBeenCalled();
  });

  it("focuses the editor when the new conversation becomes ready", () => {
    const { rerender } = render(<Composer value="" onChange={vi.fn()} onSend={vi.fn()} autoFocus disabled />);
    const input = screen.getByLabelText("向 CoScience 提问或粘贴研究任务");
    rerender(<Composer value="" onChange={vi.fn()} onSend={vi.fn()} autoFocus />);
    expect(input).toHaveFocus();
  });
});
