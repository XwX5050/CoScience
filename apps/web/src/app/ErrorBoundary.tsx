import { Component, type ErrorInfo, type ReactNode } from "react";

interface Props {
  children: ReactNode;
}

interface State {
  error: Error | null;
}

export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("CoScience UI error", error, info.componentStack);
  }

  render() {
    if (this.state.error) {
      return (
        <main className="home" id="main">
          <div className="home-inner stack">
            <h1 style={{ fontSize: 22 }}>界面出现异常</h1>
            <p className="muted">本地数据没有丢失；刷新页面可回到对话首页。错误信息：{this.state.error.message}</p>
            <button type="button" className="btn btn-primary" onClick={() => window.location.assign("/home")}>
              返回对话首页
            </button>
          </div>
        </main>
      );
    }
    return this.props.children;
  }
}
