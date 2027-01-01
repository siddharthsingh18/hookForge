import {
  Component,
  type ComponentProps,
  type ComponentType,
  createContext,
  type ErrorInfo,
  lazy,
  type ReactNode,
  Suspense,
  useContext,
  useState,
} from "react";
import { useLocation } from "react-router-dom";
import { Button, LoadingState } from "./ui";

const LazyGenerationContext = createContext(0);

function isChunkLoadError(error: unknown): boolean {
  if (!(error instanceof Error)) return false;
  return /chunk|dynamically imported module|loading css chunk|failed to fetch/i.test(
    error.message,
  );
}

/** Lazily load a named export while allowing ErrorBoundary retries to re-fetch rejected modules. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export function lazyNamed<M extends Record<string, any>, K extends keyof M>(
  load: () => Promise<M>,
  exportName: K,
): ComponentType<ComponentProps<M[K]>> {
  const build = () =>
    lazy(() =>
      load().then((mod) => ({
        default: mod[exportName] as ComponentType<ComponentProps<M[K]>>,
      })),
    );
  let lastGeneration = 0;
  let CurrentLazy = build();

  return function LazyRoute(props: ComponentProps<M[K]>) {
    const generation = useContext(LazyGenerationContext);
    if (generation !== lastGeneration) {
      lastGeneration = generation;
      CurrentLazy = build();
    }
    return <CurrentLazy {...props} />;
  };
}

interface ErrorBoundaryProps {
  resetKey: string;
  onRetry: () => void;
  onReload?: () => void;
  children: ReactNode;
}

interface ErrorBoundaryState {
  error: unknown;
}

export class RouteErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: unknown): ErrorBoundaryState {
    return { error };
  }

  componentDidUpdate(prevProps: ErrorBoundaryProps): void {
    if (this.state.error !== null && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ error: null });
    }
  }

  componentDidCatch(_error: unknown, _info: ErrorInfo): void {
    // Error UI rendered by getDerivedStateFromError.
  }

  private handleRetry = (): void => {
    this.setState({ error: null });
    this.props.onRetry();
  };

  private handleReload = (): void => {
    if (this.props.onReload) {
      this.props.onReload();
      return;
    }
    window.location.reload();
  };

  render(): ReactNode {
    if (this.state.error !== null) {
      const chunkError = isChunkLoadError(this.state.error);
      const message = chunkError
        ? "Couldn't load this page bundle. Your connection may have dropped or a newer version was deployed."
        : this.state.error instanceof Error && this.state.error.message
          ? this.state.error.message
          : "Something went wrong while loading this page.";
      return (
        <div
          role="alert"
          className="animate-fade rounded-[5px] border border-bad/30 border-l-[3px] border-l-bad bg-bad-soft px-4 py-4"
        >
          <p className="text-[14px] font-medium text-fg">
            {chunkError ? "Page failed to load" : "Unable to display this page"}
          </p>
          <p className="mt-1 text-[13px] text-fg-2">{message}</p>
          <div className="mt-3 flex flex-wrap gap-2">
            <Button size="sm" onClick={this.handleRetry}>
              Try again
            </Button>
            <Button size="sm" variant="primary" onClick={this.handleReload}>
              Reload page
            </Button>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}

export function RouteBoundary({
  children,
  fallback,
  onReload,
}: {
  children: ReactNode;
  fallback?: ReactNode;
  onReload?: () => void;
}) {
  const location = useLocation();
  const [generation, setGeneration] = useState(0);
  return (
    <LazyGenerationContext.Provider value={generation}>
      <RouteErrorBoundary
        resetKey={`${location.pathname}${location.search}`}
        onRetry={() => setGeneration((n) => n + 1)}
        onReload={onReload}
      >
        <Suspense fallback={fallback ?? <LoadingState />}>{children}</Suspense>
      </RouteErrorBoundary>
    </LazyGenerationContext.Provider>
  );
}
