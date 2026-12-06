import { create } from "zustand";

export type ThemeMode = "light" | "dark" | "system";
export type ResolvedTheme = "light" | "dark";

const STORAGE_KEY = "coscience.theme";

function readStoredTheme(): ThemeMode {
  try {
    const raw = window.localStorage?.getItem(STORAGE_KEY);
    if (raw === "light" || raw === "dark" || raw === "system") return raw;
  } catch {
    /* ignore storage errors in restricted environments */
  }
  return "light";
}

function getSystemTheme(): ResolvedTheme {
  if (typeof window !== "undefined" && typeof window.matchMedia === "function") {
    return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  return "light";
}

function resolveTheme(mode: ThemeMode): ResolvedTheme {
  return mode === "system" ? getSystemTheme() : mode;
}

function applyTheme(resolved: ResolvedTheme) {
  if (typeof document !== "undefined") {
    document.documentElement.dataset.theme = resolved;
  }
}

interface ThemeState {
  theme: ThemeMode;
  resolvedTheme: ResolvedTheme;
  setTheme: (theme: ThemeMode) => void;
  toggleTheme: () => void;
}

export const useThemeStore = create<ThemeState>((set, get) => ({
  theme: "light",
  resolvedTheme: "light",
  setTheme: (theme) => {
    const resolved = resolveTheme(theme);
    try {
      window.localStorage?.setItem(STORAGE_KEY, theme);
    } catch {
      /* ignore */
    }
    applyTheme(resolved);
    set({ theme, resolvedTheme: resolved });
  },
  toggleTheme: () => {
    const next: ThemeMode = get().resolvedTheme === "dark" ? "light" : "dark";
    get().setTheme(next);
  },
}));

let initialized = false;

export function initTheme() {
  const mode = typeof window !== "undefined" ? readStoredTheme() : "light";
  const resolved = resolveTheme(mode);
  applyTheme(resolved);
  useThemeStore.setState({ theme: mode, resolvedTheme: resolved });

  if (initialized || typeof window === "undefined" || typeof window.matchMedia !== "function") return;
  initialized = true;
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  const onChange = () => {
    const current = useThemeStore.getState().theme;
    if (current === "system") {
      const nextResolved = getSystemTheme();
      applyTheme(nextResolved);
      useThemeStore.setState({ resolvedTheme: nextResolved });
    }
  };
  if (typeof media.addEventListener === "function") {
    media.addEventListener("change", onChange);
  }
}
