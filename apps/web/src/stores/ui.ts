import { create } from "zustand";

export interface PdfReturnContext {
  path: string;
  scrollY: number;
  focusId?: string;
}

interface Toast {
  id: number;
  message: string;
  kind: "info" | "error" | "success";
}

interface UiState {
  activeProjectId: string | null;
  setActiveProjectId: (projectId: string | null) => void;
  drawerOpen: boolean;
  setDrawerOpen: (open: boolean) => void;
  draft: string;
  setDraft: (value: string) => void;
  activeDimension: string | null;
  setActiveDimension: (key: string | null) => void;
  inspectorCellId: string | null;
  openInspector: (cellId: string) => void;
  closeInspector: () => void;
  pdfReturn: PdfReturnContext | null;
  setPdfReturn: (context: PdfReturnContext) => void;
  clearPdfReturn: () => void;
  matrixFilter: string[];
  toggleDimension: (key: string) => void;
  clearMatrixFilter: () => void;
  toasts: Toast[];
  pushToast: (message: string, kind?: Toast["kind"]) => void;
  dismissToast: (id: number) => void;
}

let toastSeed = 0;

export const useUiStore = create<UiState>((set) => ({
  activeProjectId: null,
  setActiveProjectId: (activeProjectId) => set({ activeProjectId }),
  drawerOpen: false,
  setDrawerOpen: (drawerOpen) => set({ drawerOpen }),
  draft: "",
  setDraft: (draft) => set({ draft }),
  activeDimension: null,
  setActiveDimension: (activeDimension) => set({ activeDimension }),
  inspectorCellId: null,
  openInspector: (inspectorCellId) => set({ inspectorCellId }),
  closeInspector: () => set({ inspectorCellId: null }),
  pdfReturn: null,
  setPdfReturn: (pdfReturn) => set({ pdfReturn }),
  clearPdfReturn: () => set({ pdfReturn: null }),
  matrixFilter: [],
  toggleDimension: (key) =>
    set((state) => ({
      matrixFilter: state.matrixFilter.includes(key) ? state.matrixFilter.filter((item) => item !== key) : [...state.matrixFilter, key],
    })),
  clearMatrixFilter: () => set({ matrixFilter: [] }),
  toasts: [],
  pushToast: (message, kind = "info") =>
    set((state) => {
      const next = [...state.toasts.filter((toast) => toast.message !== message), { id: ++toastSeed, message, kind }];
      return { toasts: next.slice(-3) };
    }),
  dismissToast: (id) => set((state) => ({ toasts: state.toasts.filter((toast) => toast.id !== id) })),
}));
