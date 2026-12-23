import { act, fireEvent, render, screen } from "@testing-library/react";
import { BrowserRouter, Link, useNavigate } from "react-router";
import useLogSearch from "../hooks/useLogSearch";

function SearchBox() {
  const search = useLogSearch();
  const navigate = useNavigate();
  return (
    <>
      <input aria-label="Search" value={search.input} onChange={(event) => search.setInput(event.target.value)} />
      <output>{search.query}</output>
      <Link to="/logs?q=heater">Saved search</Link>
      <button onClick={() => navigate(`/logs/unit1${search.urlSuffix}`)}>Select unit</button>
    </>
  );
}

const box = () => screen.getByRole("textbox", { name: "Search" });
const type = (value) => fireEvent.change(box(), { target: { value } });
const pauseTyping = () => act(() => { jest.advanceTimersByTime(300); });

describe("useLogSearch", () => {
  beforeEach(() => {
    jest.useFakeTimers();
    window.history.replaceState(null, "", "/logs");
    render(<BrowserRouter><SearchBox /></BrowserRouter>);
  });

  afterEach(() => {
    jest.useRealTimers();
  });

  test("keeps text typed while the previous search is being saved to the URL", () => {
    type("pump");
    act(() => {
      jest.advanceTimersByTime(300);
      type("pumps"); // React hasn't rendered the new URL yet.
    });
    expect(box()).toHaveValue("pumps");
    pauseTyping();
    expect(screen.getByRole("status")).toHaveTextContent(/^pumps$/);
    expect(window.location.search).toBe("?q=pumps");
  });

  test("keeps a trailing space while typing the next word", () => {
    type("pump ");
    pauseTyping();
    expect(window.location.search).toBe("?q=pump");
    expect(box()).toHaveValue("pump ");
  });

  test("clears the search from the URL", () => {
    type("pump");
    pauseTyping();
    type("");
    pauseTyping();
    expect(window.location.search).toBe("");
    expect(box()).toHaveValue("");
  });

  test("other navigation discards unsaved text", () => {
    type("pump");
    fireEvent.click(screen.getByText("Saved search"));
    expect(box()).toHaveValue("heater");
    pauseTyping();
    expect(window.location.search).toBe("?q=heater");
  });

  test("selecting a unit keeps unsaved text", () => {
    type("pump");
    fireEvent.click(screen.getByText("Select unit"));
    expect(window.location.pathname + window.location.search).toBe("/logs/unit1?q=pump");
    expect(box()).toHaveValue("pump");
  });
});
