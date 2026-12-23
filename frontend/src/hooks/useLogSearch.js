import { useEffect, useState } from "react";
import { useLocation, useNavigationType, useSearchParams } from "react-router";

const SEARCH_DEBOUNCE_MS = 300;

// The `q` URL parameter is the search. Text being typed is a draft on top of it, saved to the URL after a pause.
export default function useLogSearch() {
  const location = useLocation();
  const navigationType = useNavigationType();
  const [searchParams, setSearchParams] = useSearchParams();
  const query = searchParams.get("q") || "";
  const [draft, setDraft] = useState(null);
  const input = draft ?? query;
  const pendingQuery = input.trim();

  // Saving a draft replaces the history entry. Any other navigation, like back/forward, discards the draft.
  const [locationKey, setLocationKey] = useState(location.key);
  if (location.key !== locationKey) {
    setLocationKey(location.key);
    if (navigationType !== "REPLACE") setDraft(null);
  }

  useEffect(() => {
    if (draft === null || pendingQuery === query) return undefined;
    const timeout = setTimeout(() => {
      setSearchParams((params) => {
        const next = new URLSearchParams(params);
        if (pendingQuery) {
          next.set("q", pendingQuery);
        } else {
          next.delete("q");
        }
        return next;
      }, { replace: true });
    }, SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timeout);
  }, [draft, pendingQuery, query, setSearchParams]);

  return {
    input,
    setInput: setDraft,
    query,
    // For links to the same logs of another Pioreactor. Includes text that isn't in the URL yet.
    urlSuffix: pendingQuery ? `?q=${encodeURIComponent(pendingQuery)}` : "",
  };
}
