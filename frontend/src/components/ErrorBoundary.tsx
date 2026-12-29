import { Component, type ErrorInfo, type ReactNode } from "react";
import { RotateCcw } from "lucide-react";

interface Props {
  children: ReactNode;
}

interface State {
  hasError: boolean;
  errorMessage: string;
}

export class ErrorBoundary extends Component<Props, State> {
  state: State = { hasError: false, errorMessage: "" };

  static getDerivedStateFromError(error: Error): State {
    return {
      hasError: true,
      errorMessage: error?.message || "An unexpected UI error occurred.",
    };
  }

  componentDidCatch(_error: Error, _info: ErrorInfo): void {
    // Error stays local in-app; no external telemetry is ever transmitted.
  }

  private handleReset = (): void => {
    this.setState({ hasError: false, errorMessage: "" });
  };

  render(): ReactNode {
    if (this.state.hasError) {
      return (
        <div className="card stack-sm" role="alert" style={{ maxWidth: 560, margin: "40px auto" }}>
          <h2 style={{ margin: 0 }}>Something went wrong on this view</h2>
          <p className="muted" style={{ margin: 0 }}>
            Your local database and media files are untouched. Try recovering this view or returning to Overview.
          </p>
          <pre className="muted mono" style={{ whiteSpace: "pre-wrap", fontSize: 12, margin: 0 }}>
            {this.state.errorMessage}
          </pre>
          <div className="btn-group">
            <button type="button" className="btn btn-primary btn-sm" onClick={this.handleReset}>
              <RotateCcw size={13} aria-hidden="true" /> Retry View
            </button>
            <a href="/" className="btn btn-sm">Go to Overview</a>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}
