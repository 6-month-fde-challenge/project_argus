import { describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { Button, EmptyState, ErrorState, Stat, StatusBadge } from "./core";
import { FEATURES } from "@/app/features";

describe("shared UI", () => {
  it("StatusBadge shows the status and pulses only while active", () => {
    const { container, rerender } = render(<StatusBadge status="running" />);
    expect(screen.getByText("running")).toBeInTheDocument();
    const dots = () => container.querySelectorAll("span span").length;
    const running = dots();
    rerender(<StatusBadge status="succeeded" />);
    expect(screen.getByText("succeeded")).toBeInTheDocument();
    expect(dots()).toBeLessThan(running);
    rerender(<StatusBadge status="something-new" />);           // unknown statuses still render
    expect(screen.getByText("something-new")).toBeInTheDocument();
  });

  it("EmptyState renders title, hint and action", () => {
    render(<EmptyState title="No runs yet" hint="Launch one" action={<button>Launch</button>} />);
    expect(screen.getByText("No runs yet")).toBeInTheDocument();
    expect(screen.getByText("Launch one")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Launch" })).toBeInTheDocument();
  });

  it("ErrorState shows the message and retries", () => {
    const retry = vi.fn();
    render(<ErrorState error={new Error("platform unreachable")} retry={retry} />);
    expect(screen.getByText("platform unreachable")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(retry).toHaveBeenCalledOnce();
  });
});

describe("Button", () => {
  it("asChild renders its single child element with button styling (no Slot crash)", () => {
    render(<Button asChild variant="primary"><a href="/launch">Launch</a></Button>);
    const link = screen.getByRole("link", { name: "Launch" });
    expect(link.tagName).toBe("A");
    expect(link.className).toMatch(/rounded/);
  });

  it("shows a spinner and disables itself while loading", () => {
    render(<Button loading>Save</Button>);
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });
});

describe("feature registry", () => {
  it("has unique ids, unique nav paths and at least one route per feature", () => {
    const ids = FEATURES.map((f) => f.id);
    expect(new Set(ids).size).toBe(ids.length);
    const paths = FEATURES.flatMap((f) => (f.nav ? [f.nav.path] : []));
    expect(new Set(paths).size).toBe(paths.length);
    for (const f of FEATURES) expect(f.routes.length).toBeGreaterThan(0);
  });
});

describe("Stat", () => {
  it("never counts below zero when a frame's timestamp predates the animation start", () => {
    // rAF passes the frame's start time, which can be earlier than performance.now() read in the effect
    const frames: FrameRequestCallback[] = [];
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((cb) => { frames.push(cb); return frames.length; });
    vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => {});
    vi.spyOn(performance, "now").mockReturnValue(10_000);
    render(<Stat label="transactions" value={507} format={(v) => String(Math.round(v ?? 0))} />);
    act(() => frames.shift()?.(2_000));                    // 8 s "before" the start: k would be -11
    expect(screen.getByText("0")).toBeInTheDocument();
    act(() => frames.shift()?.(20_000));                   // well past the 700 ms tween
    expect(screen.getByText("507")).toBeInTheDocument();
    vi.restoreAllMocks();
  });
});
