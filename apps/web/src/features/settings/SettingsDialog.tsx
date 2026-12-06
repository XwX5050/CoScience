import { useEffect, useRef, type ReactNode } from "react";
import { Icon, type IconName } from "../../components/Icon";

export type SettingsCategory = "general" | "account" | "model" | "shortcuts" | "about";

const categories: Array<{ id: SettingsCategory; label: string; icon: IconName }> = [
  { id: "general", label: "通用", icon: "sliders" },
  { id: "account", label: "账户", icon: "user" },
  { id: "model", label: "模型供应商", icon: "cpu" },
  { id: "shortcuts", label: "快捷键", icon: "keyboard" },
  { id: "about", label: "关于", icon: "info" },
];

interface Props {
  category: SettingsCategory;
  onCategoryChange: (category: SettingsCategory) => void;
  onClose: () => void;
  children: ReactNode;
}

export function SettingsDialog({ category, onCategoryChange, onClose, children }: Props) {
  const ref = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (!dialog.open) {
      dialog.showModal();
      dialog.focus({ preventScroll: true });
    }
    if ("closedBy" in HTMLDialogElement.prototype) return;
    let pressedOutside = false;
    const outside = (event: PointerEvent) => {
      const rect = dialog.getBoundingClientRect();
      return event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom;
    };
    const pointerDown = (event: PointerEvent) => {
      pressedOutside = outside(event);
    };
    const pointerUp = (event: PointerEvent) => {
      if (pressedOutside && outside(event)) dialog.close();
      pressedOutside = false;
    };
    dialog.addEventListener("pointerdown", pointerDown);
    dialog.addEventListener("pointerup", pointerUp);
    return () => {
      dialog.removeEventListener("pointerdown", pointerDown);
      dialog.removeEventListener("pointerup", pointerUp);
    };
  }, []);

  return (
    <dialog
      ref={ref}
      tabIndex={-1}
      className="settings-dialog"
      aria-labelledby="settings-title"
      onClose={onClose}
      {...({ closedby: "any" } as object)}
    >
      <aside className="settings-sidebar">
        <h1 id="settings-title">设置</h1>
        <nav className="settings-nav" aria-label="设置分类">
          {categories.map((item) => (
            <button
              key={item.id}
              type="button"
              className={`settings-nav-item${category === item.id ? " active" : ""}`}
              aria-current={category === item.id ? "page" : undefined}
              onClick={() => onCategoryChange(item.id)}
            >
              <span aria-hidden="true" className="settings-nav-icon">
                <Icon name={item.icon} size={15} />
              </span>
              <span>{item.label}</span>
            </button>
          ))}
        </nav>
      </aside>
      <div className="settings-main">
        <form className="settings-close" method="dialog">
          <button type="submit" className="btn btn-ghost btn-icon" aria-label="关闭设置">
            <Icon name="x" size={16} />
          </button>
        </form>
        <section className="settings-panel">{children}</section>
      </div>
    </dialog>
  );
}
