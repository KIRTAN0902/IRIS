import { lazy, Suspense, useEffect } from "react";
import { useSearchParams } from "react-router-dom";
import { useLensStore, type IrisLens } from "@/stores/lensStore";
import { ProductivityHomePage } from "@/features/home/ProductivityHomePage";

const StudioLens = lazy(() =>
  import("@/features/studio/StudioLens").then((m) => ({ default: m.StudioLens })),
);
const HorizonLens = lazy(() =>
  import("@/features/horizon/HorizonLens").then((m) => ({ default: m.HorizonLens })),
);
const FleetLens = lazy(() =>
  import("@/features/fleet/FleetLens").then((m) => ({ default: m.FleetLens })),
);
const VaultLens = lazy(() =>
  import("@/features/vault/VaultLens").then((m) => ({ default: m.VaultLens })),
);

function LensFallback() {
  return (
    <div className="flex h-[calc(100vh-3.5rem)] items-center justify-center bg-ops-ground text-xs text-ink-faint animate-pulse">
      Loading lens…
    </div>
  );
}

export function IrisOSStage() {
  const [params] = useSearchParams();
  const activeLens = useLensStore((s) => s.activeLens);
  const setActiveLens = useLensStore((s) => s.setActiveLens);
  const setHorizonTab = useLensStore((s) => s.setHorizonTab);
  const setVaultTab = useLensStore((s) => s.setVaultTab);

  const queryLens = params.get("lens") as IrisLens | null;
  const queryTab = params.get("tab");

  // Sync URL query params with lens store
  useEffect(() => {
    if (queryLens && ["home", "studio", "horizon", "fleet", "vault"].includes(queryLens)) {
      setActiveLens(queryLens);
    }
    if (queryTab) {
      if (
        [
          "overview",
          "priorities",
          "schedule",
          "routines",
          "projects",
          "finance",
          "fitness",
          "diary",
        ].includes(queryTab)
      ) {
        setHorizonTab(queryTab as Parameters<typeof setHorizonTab>[0]);
      }
      if (["graph", "vault", "memories", "mesh"].includes(queryTab)) {
        setVaultTab(queryTab as Parameters<typeof setVaultTab>[0]);
      }
    }
  }, [queryLens, queryTab, setActiveLens, setHorizonTab, setVaultTab]);

  return (
    <div className="flex-1 min-w-0 bg-ops-ground">
      {(activeLens === "home" || !activeLens) && <ProductivityHomePage />}
      {activeLens === "studio" && (
        <Suspense fallback={<LensFallback />}>
          <StudioLens />
        </Suspense>
      )}
      {activeLens === "horizon" && (
        <Suspense fallback={<LensFallback />}>
          <HorizonLens />
        </Suspense>
      )}
      {activeLens === "fleet" && (
        <Suspense fallback={<LensFallback />}>
          <FleetLens />
        </Suspense>
      )}
      {activeLens === "vault" && (
        <Suspense fallback={<LensFallback />}>
          <VaultLens />
        </Suspense>
      )}
    </div>
  );
}
