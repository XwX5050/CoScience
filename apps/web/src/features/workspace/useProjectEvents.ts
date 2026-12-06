import { useEffect, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { subscribeEvents, type SseEvent } from "../../api/client";
import { useOptionalChat } from "../chat/ChatContext";

const cursorKey = (projectId: string) => `coscience.events.${projectId}`;

interface ProjectEventOptions {
  /** Apply chat deltas/completions to the shared conversation state. */
  onChatEvent?: (event: SseEvent) => void;
}

/** Refresh server state from the durable SSE stream (cursor-based, replayable).
 *
 * The last delivered seq is persisted per project; a disconnect reconnects with
 * bounded backoff and resumes from that cursor. On reconnect we refetch the
 * snapshot once so any events missed while offline are reconciled without
 * polling every second.
 */
export function useProjectEvents(projectId: string | null, options: ProjectEventOptions = {}) {
  const queryClient = useQueryClient();
  const cursorRef = useRef<number>(0);
  // Forward chat deltas/completions to the shared conversation state even when
  // the caller (for example the project Agent drawer) does not pass a handler.
  const chat = useOptionalChat();
  const onChatEventRef = useRef(options.onChatEvent ?? chat?.applyEvent);
  const fallbackChatRef = useRef(chat);

  useEffect(() => {
    fallbackChatRef.current = chat;
  });

  useEffect(() => {
    onChatEventRef.current = options.onChatEvent;
  }, [options.onChatEvent]);

  useEffect(() => {
    if (!projectId) return;
    cursorRef.current = Number(sessionStorage.getItem(cursorKey(projectId)) ?? 0);
    const stop = subscribeEvents(
      { projectId, cursor: cursorRef.current },
      {
        onEvent: (event) => {
          if (event.id > cursorRef.current) {
            cursorRef.current = event.id;
            sessionStorage.setItem(cursorKey(projectId), String(event.id));
          }
          if (event.type.startsWith("message.") || event.type === "turn.cancelled") {
            (onChatEventRef.current ?? fallbackChatRef.current?.applyEvent)?.(event);
          }
          if (event.type === "task.created" || event.type === "task.progress") {
            void queryClient.invalidateQueries({ queryKey: ["project", projectId] });
            void queryClient.invalidateQueries({ queryKey: ["tasks", projectId] });
            void queryClient.invalidateQueries({ queryKey: ["task"] });
          }
          if (event.type === "task.finished") {
            void queryClient.invalidateQueries({ queryKey: ["project", projectId] });
            void queryClient.invalidateQueries({ queryKey: ["tasks", projectId] });
            void queryClient.invalidateQueries({ queryKey: ["task"] });
            void queryClient.invalidateQueries({ queryKey: ["document"] });
            // Parsing may have just completed: refresh the open PDF page too.
            void queryClient.invalidateQueries({ queryKey: ["page"] });
          }
          if (event.type === "document.parsed") {
            void queryClient.invalidateQueries({ queryKey: ["project", projectId] });
            void queryClient.invalidateQueries({ queryKey: ["document"] });
            void queryClient.invalidateQueries({ queryKey: ["page"] });
            void queryClient.invalidateQueries({ queryKey: ["evidence"] });
          }
          if (event.type === "document.analyzed") {
            void queryClient.invalidateQueries({ queryKey: ["project", projectId] });
            void queryClient.invalidateQueries({ queryKey: ["document"] });
            void queryClient.invalidateQueries({ queryKey: ["evidence"] });
            void queryClient.invalidateQueries({ queryKey: ["matrix"] });
          }
          if (event.type === "matrix.generated") {
            void queryClient.invalidateQueries({ queryKey: ["matrix"] });
            void queryClient.invalidateQueries({ queryKey: ["project", projectId] });
          }
          if (
            event.type === "message.completed" ||
            event.type === "message.failed" ||
            event.type === "turn.cancelled"
          ) {
            void queryClient.invalidateQueries({ queryKey: ["messages"] });
          }
        },
        onReconnect: () => {
          // Snapshot reconciliation after an outage; events stay incremental.
          void queryClient.invalidateQueries({ queryKey: ["bootstrap"] });
          void queryClient.invalidateQueries({ queryKey: ["project", projectId] });
          void queryClient.invalidateQueries({ queryKey: ["tasks", projectId] });
          void queryClient.invalidateQueries({ queryKey: ["task"] });
          void queryClient.invalidateQueries({ queryKey: ["page"] });
        },
      },
    );
    return stop;
  }, [projectId, queryClient]);
}
