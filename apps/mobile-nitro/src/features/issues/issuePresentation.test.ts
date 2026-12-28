import { describe, expect, it } from "@effect/vitest";
import type { IssueComment, IssueEvent } from "@t3tools/contracts/issue";
import { mSource } from "gt-i18n";

import { issueStatus, issueTimeline } from "./issuePresentation.ts";

const comment = (id: string, createdAt: string): IssueComment => ({
  id,
  author: null,
  body: id,
  createdAt,
  url: null,
});

const closed: IssueEvent = {
  id: "closed",
  kind: "closed",
  actor: null,
  createdAt: "2026-11-01T02:00:00Z",
  detail: null,
};

describe("issueTimeline", () => {
  it("interleaves events with comments and drops a comment two pages both carry", () => {
    const timeline = issueTimeline(
      { comments: [comment("b", "2026-11-01T03:00:00Z")], events: [closed] },
      mSource,
      [comment("a", "2026-11-01T01:00:00Z"), comment("b", "2026-11-01T03:00:00Z")],
    );
    expect(
      timeline.map((entry) => (entry.kind === "comment" ? entry.comment.id : "event")),
    ).toEqual(["a", "event", "b"]);
  });
});

describe("issueStatus", () => {
  it("picks distinct icons for typed open issues while preserving closed icons", () => {
    expect(
      issueStatus({ category: "open", name: "In Progress" }, { name: "Sub-task", kind: "subtask" }),
    ).toEqual({ label: "Sub-task · In Progress", icon: "flowchart", tone: "success" });
    expect(issueStatus({ category: "open", name: "Open" }, { name: "Task", kind: "task" })).toEqual(
      { label: "Task · Open", icon: "ticket", tone: "success" },
    );
    expect(
      issueStatus(
        { category: "closed", name: "Done", closeReason: "completed" },
        { name: "Sub-task", kind: "subtask" },
      ),
    ).toEqual({ label: "Sub-task · Done", icon: "checkmark.circle", tone: "merged" });
  });
});
