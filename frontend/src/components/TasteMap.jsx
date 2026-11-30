import { lazy, Suspense, useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { errorMessage, getTasteMap } from "../api/client";
import { useAuth } from "../context/AuthContext";
import MediaRow, { MediaGrid } from "./MediaRow";
import { Message, Spinner, btn } from "./ui";

// three.js only loads when the Space view is opened.
const TasteSpace = lazy(() => import("./TasteSpace"));

export const POCKET_COLORS = ["#fbbf24", "#38bdf8", "#c084fc", "#34d399", "#fb7185"];
const VIEW_KEY = "mm_taste_view";

const readView = () => {
  try {
    return localStorage.getItem(VIEW_KEY) === "list" ? "list" : "space";
  } catch {
    return "space";
  }
};
const saveView = (v) => {
  try {
    localStorage.setItem(VIEW_KEY, v);
  } catch {
    /* storage unavailable */
  }
};

const colorOf = (pocket) => (pocket == null ? "#e5e5e5" : POCKET_COLORS[pocket % POCKET_COLORS.length]);

function ViewSwitch({ value, onChange }) {
  const opt = (v, icon, label) => (
    <button
      role="tab"
      aria-selected={value === v}
      onClick={() => onChange(v)}
      className={`flex items-center gap-2 rounded-full px-4 py-1.5 text-sm font-medium transition ${
        value === v ? "bg-white text-black shadow" : "text-neutral-300 hover:text-white"
      }`}
    >
      <span aria-hidden>{icon}</span>
      {label}
    </button>
  );
  return (
    <div role="tablist" aria-label="Taste map view" className="inline-flex rounded-full bg-neutral-800/80 p-1 ring-1 ring-white/10">
      {opt("space", "✦", "Space")}
      {opt("list", "▦", "List")}
    </div>
  );
}

function SkyPlaceholder({ children }) {
  return <div className="flex h-full flex-col items-center justify-center gap-3 text-sm text-neutral-400">{children}</div>;
}

export default function TasteMap() {
  const { user } = useAuth();
  const [view, setViewState] = useState(readView);
  const [seed, setSeed] = useState(null); // { key, title } of a clicked star
  const [pocket, setPocket] = useState(null);
  const setView = (v) => {
    setViewState(v);
    saveView(v);
  };

  const full = useQuery({
    queryKey: ["tasteMap", user?.uid, seed?.key ?? null],
    queryFn: () => getTasteMap(seed?.key),
    placeholderData: keepPreviousData,
    staleTime: 5 * 60 * 1000,
    retry: false,
  });
  // A clicked star first gets picks from titles already on the map (fast), then the full
  // search around it replaces them when it arrives.
  const quick = useQuery({
    queryKey: ["tasteMap", user?.uid, seed?.key ?? null, "quick"],
    queryFn: () => getTasteMap(seed.key, true),
    enabled: !!seed,
    staleTime: 5 * 60 * 1000,
    retry: false,
  });
  const fullReady = full.data && !full.isPlaceholderData;
  const data = seed && !fullReady && quick.data ? quick.data : full.data;
  const { isLoading, isFetching, isError, error } = full;

  // Stars stay put between clicks (the backend keeps the same projection), so every star
  // seen while exploring stays in the sky until the profile view is reloaded.
  const [sky, setSky] = useState(() => new Map());
  useEffect(() => {
    if (!data) return;
    setSky((prev) => {
      const next = data.mode === "profile" ? new Map() : new Map(prev);
      data.points.forEach((p) => next.set(p.key, { ...next.get(p.key), ...p }));
      return next;
    });
  }, [data]);
  const points = useMemo(() => [...sky.values()], [sky]);

  const showingSeed = seed && data?.mode === "seed" && data.seed?.key === seed.key;
  const results = useMemo(() => {
    const all = data?.results || [];
    return pocket == null || seed ? all : all.filter((r) => r.pocket === pocket);
  }, [data, pocket, seed]);

  const pick = (p) => {
    setPocket(null);
    setSeed({ key: p.key, title: p.title });
  };

  if (isError && !data) {
    return error?.response?.status === 404 ? (
      <Message title="Nothing to map yet" action={<Link to="/browse" className={btn.primary}>Find something to save</Link>}>
        Save or rate a few titles and they'll become stars here.
      </Message>
    ) : (
      <Message title="Couldn't build your taste map" tone="error">
        {errorMessage(error)}
      </Message>
    );
  }

  const header = (
    <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
      <div className="-mx-4 flex min-h-9 min-w-0 basis-full items-center gap-2 overflow-x-auto px-4 [scrollbar-width:none] sm:mx-0 sm:flex-1 sm:basis-auto sm:flex-wrap sm:px-0 [&::-webkit-scrollbar]:hidden">
        {seed ? (
          <button
            onClick={() => setSeed(null)}
            className="flex shrink-0 items-center gap-2 rounded-full bg-white/10 px-3 py-1.5 text-sm text-white ring-1 ring-white/20 transition hover:bg-white/15"
          >
            <span aria-hidden>✦</span> Near {seed.title}
            {isFetching && !showingSeed ? <Spinner className="h-3.5 w-3.5" /> : <span aria-label="Back to your taste" className="text-neutral-400">✕</span>}
          </button>
        ) : (
          (data?.pockets || []).map((p) => (
            <button
              key={p.id}
              onClick={() => setPocket(pocket === p.id ? null : p.id)}
              aria-pressed={pocket === p.id}
              title={p.tags.join(", ")}
              className={`flex max-w-[16rem] shrink-0 items-center gap-2 rounded-full px-3 py-1.5 text-xs transition ${
                pocket === p.id ? "bg-white/15 text-white ring-1 ring-white/30" : "bg-neutral-900 text-neutral-300 hover:text-white"
              } ${pocket != null && pocket !== p.id ? "opacity-50" : ""}`}
            >
              <span className="h-2 w-2 shrink-0 rounded-full" style={{ background: colorOf(p.id), boxShadow: `0 0 8px ${colorOf(p.id)}` }} />
              <span className="truncate">{p.label}</span>
            </button>
          ))
        )}
      </div>
      <ViewSwitch value={view} onChange={setView} />
    </div>
  );

  const footer = (item) => (
    <div className="mt-1 flex items-center justify-between gap-2 text-xs" title={item.tags?.join(" · ")}>
      <span className="truncate" style={{ color: seed ? "#e5e5e5" : colorOf(item.pocket) }}>
        {item.match}% · {item.because.title}
      </span>
      <button
        onClick={() => pick({ key: item.key, title: item.title || item.name })}
        aria-label={`More like ${item.title || item.name}`}
        title="More like this"
        className="shrink-0 text-neutral-500 transition hover:text-white"
      >
        ✦
      </button>
    </div>
  );

  return (
    <>
      {header}

      {view === "space" ? (
        <>
          <div className="relative h-[min(64vh,620px)] min-h-[360px] overflow-hidden rounded-2xl bg-[radial-gradient(ellipse_at_center,#14182a_0%,#07080d_70%)] ring-1 ring-white/5">
            {isLoading ? (
              <SkyPlaceholder>
                <Spinner />
                Mapping your taste…
              </SkyPlaceholder>
            ) : (
              <Suspense fallback={<SkyPlaceholder><Spinner /></SkyPlaceholder>}>
                <TasteSpace
                  points={points}
                  results={data?.results || []}
                  seedKey={showingSeed ? seed.key : null}
                  activePocket={seed ? null : pocket}
                  axes={data?.axes || []}
                  colors={POCKET_COLORS}
                  onPick={pick}
                />
              </Suspense>
            )}
            <p className="pointer-events-none absolute left-4 top-3 text-[11px] text-neutral-500">Drag to orbit · tap a star</p>
            {isFetching && !isLoading && (
              <span className="absolute right-4 top-3"><Spinner className="h-4 w-4" /></span>
            )}
            <div className="pointer-events-none absolute bottom-3 left-4 flex gap-3 text-[11px] text-neutral-500">
              <span className="flex items-center gap-1.5"><span className="h-2 w-2 rounded-full bg-amber-300 shadow-[0_0_6px_#fcd34d]" />yours</span>
              <span className="flex items-center gap-1.5"><span className="h-1.5 w-1.5 rounded-full bg-sky-300" />picks</span>
              <span className="flex items-center gap-1.5"><span className="h-1 w-1 rounded-full bg-neutral-500" />nearby</span>
            </div>
          </div>
          <div className="mt-6">
            <MediaRow
              title={showingSeed ? `Near ${seed.title}` : "Picks for your taste"}
              items={results}
              loading={isLoading}
              showType
              emptyText="No picks here yet."
            />
          </div>
        </>
      ) : !isLoading && results.length === 0 ? (
        <Message title="No picks here yet">Save or rate a few more titles to widen the map.</Message>
      ) : (
        <MediaGrid items={results} loading={isLoading} showType renderFooter={footer} />
      )}
    </>
  );
}
