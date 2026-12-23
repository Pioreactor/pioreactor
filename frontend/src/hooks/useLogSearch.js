import { useEffect, useState } from "react";
import { useSearchParams } from "react-router";

const SEARCH_DEBOUNCE_MS = 300;

// The search box updates on every keystroke; the `q` URL parameter, and so the query, follows after a pause in typing.
export default function useLogSearch() {
  const [searchParams, setSearchParams] = useSearchParams();
  const query = searchParams.get("q") || "";
  const [input, setInput] = useState(query);

  // Back/forward navigation supersedes an uncommitted edit.
  const [previousQuery, setPreviousQuery] = useState(query);
  if (query !== previousQuery) {
    setPreviousQuery(query);
    if (input.trim() !== query) setInput(query);
  }

  useEffect(() => {
    const trimmed = input.trim();
    if (trimmed === query) return undefined;
    const timeout = setTimeout(() => {
      setSearchParams((params) => {
        const next = new URLSearchParams(params);
        if (trimmed) {
          next.set("q", trimmed);
        } else {
          next.delete("q");
        }
        return next;
      }, { replace: true });
    }, SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timeout);
  }, [input, query, setSearchParams]);

  return { input, setInput, query };
}
