import { create } from "zustand";

interface HealthState {
  degraded: boolean;
  reason: string | null;
  markDegraded: (reason: string) => void;
  clear: () => void;
}

export const useHealthStore = create<HealthState>((set) => ({
  degraded: false,
  reason: null,
  markDegraded: (reason) => set({ degraded: true, reason }),
  clear: () => set({ degraded: false, reason: null }),
}));

export function markServiceDegraded(reason: string): void {
  useHealthStore.getState().markDegraded(reason);
}
