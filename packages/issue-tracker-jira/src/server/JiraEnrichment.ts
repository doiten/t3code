import * as Effect from "effect/Effect";
import * as Option from "effect/Option";
import * as Schema from "effect/Schema";

import { isSameServerUrl, parseLoopbackHttpUrl } from "./JiraApi.ts";

export const ENRICHMENT_START = "<!-- t3code:jira-enrichment:start -->";
export const ENRICHMENT_END = "<!-- t3code:jira-enrichment:end -->";

const OptionalText = Schema.optional(Schema.NullOr(Schema.String));
const RelatedIssueFields = {
  key: Schema.String,
  summary: OptionalText,
  status: OptionalText,
  type: OptionalText,
  jiraUrl: OptionalText,
};
const RelatedIssue = Schema.Struct(RelatedIssueFields);
const Enrichment = Schema.Struct({
  key: Schema.String,
  jiraUrl: OptionalText,
  priority: OptionalText,
  prdLink: OptionalText,
  parentIssue: Schema.optional(Schema.NullOr(RelatedIssue)),
  subtasks: Schema.optional(
    Schema.NullOr(
      Schema.Array(
        Schema.Struct({
          ...RelatedIssueFields,
          assignee: Schema.optional(
            Schema.NullOr(Schema.Struct({ displayName: OptionalText, name: OptionalText })),
          ),
        }),
      ),
    ),
  ),
  displayFields: Schema.optional(Schema.NullOr(Schema.Record(Schema.String, Schema.Unknown))),
  estimate: Schema.optional(
    Schema.NullOr(
      Schema.Struct({
        workloadDays: Schema.optional(Schema.NullOr(Schema.Number)),
        plannedFinishDate: OptionalText,
      }),
    ),
  ),
});
const decodeEnrichment = Schema.decodeUnknownOption(Enrichment);

function parseHttpUrl(raw: string): URL | null {
  const url = URL.parse(raw);
  return url !== null && (url.protocol === "http:" || url.protocol === "https:") ? url : null;
}

export function parseEnrichmentOrigins(raw: string): ReadonlyArray<string> {
  const origins = new Set<string>();
  for (const entry of raw.split(",")) {
    const url = parseLoopbackHttpUrl(entry.trim());
    if (url !== null && url.href === `${url.origin}${url.pathname}`) {
      origins.add(url.href.replace(/\/+$/u, ""));
    }
  }
  return [...origins];
}

export function parseLabelColors(raw: string): ReadonlyMap<string, string> {
  const colors = new Map<string, string>();
  for (const entry of raw.split(",")) {
    const [, name, color] = /^([^=]+)=\s*#?([\da-f]{6})$/iu.exec(entry.trim()) ?? [];
    if (name && color) colors.set(name.trim().toLowerCase(), color.toLowerCase());
  }
  return colors;
}

export const fetchIssueEnrichment = Effect.fn("JiraEnrichment.fetchIssueEnrichment")(function* (
  fetchLoopbackJson: (url: string) => Effect.Effect<unknown | null>,
  origins: ReadonlyArray<string>,
  { issueKey, jiraOrigin }: { readonly issueKey: string; readonly jiraOrigin: string },
) {
  for (const origin of origins) {
    const response = yield* fetchLoopbackJson(
      `${origin}/api/jira/issues/${encodeURIComponent(issueKey)}?trackView=0`,
    );
    const enrichment = Option.getOrNull(decodeEnrichment(response));
    if (enrichment === null || enrichment.key.toUpperCase() !== issueKey.toUpperCase()) continue;
    const jiraUrl = enrichment.jiraUrl?.trim();
    if (!jiraUrl || isSameServerUrl(jiraOrigin, jiraUrl)) return enrichment;
  }
  return null;
});

const oneLine = (text: string) => text.trim().replace(/\s+/gu, " ");
const plain = (text: string) =>
  oneLine(text).replace(/[\\`*~[\]<>&]|(?<![\p{L}\p{N}])_|_(?![\p{L}\p{N}])/gu, "\\$&");
const summarySuffix = (value: string | null | undefined) => {
  const summary = value?.trim();
  return summary ? ` - ${plain(summary)}` : "";
};
const link = (label: string, url: string) =>
  `[${plain(label)}](${url.replace(/[\\()]/gu, "\\$&")})`;
const code = (text: string) => {
  const ticks = "`".repeat(
    (text.match(/`+/gu) ?? []).reduce((longest, run) => Math.max(longest, run.length), 0) + 1,
  );
  return text.startsWith("`") || text.endsWith("`")
    ? `${ticks} ${text} ${ticks}`
    : `${ticks}${text}${ticks}`;
};

function relatedIssueLink(issue: typeof RelatedIssue.Type, jiraOrigin: string): string {
  const url = URL.parse(issue.jiraUrl ?? "");
  const destination =
    url !== null &&
    url.username === "" &&
    url.password === "" &&
    isSameServerUrl(jiraOrigin, url.href)
      ? url.href
      : `${jiraOrigin}/browse/${encodeURIComponent(issue.key.toWellFormed())}`;
  return link(issue.key, destination);
}

export function formatEnrichmentMarkdown(
  enrichment: typeof Enrichment.Type,
  jiraOrigin: string,
): string | null {
  const rows: Array<readonly [string, string]> = [];
  const priority = enrichment.priority?.trim();
  if (priority) rows.push(["Priority", plain(priority)]);
  const prdLink = enrichment.prdLink?.trim();
  const prdUrl = prdLink ? parseHttpUrl(prdLink) : null;
  if (prdUrl !== null) rows.push(["PRD", link("Open PRD", prdUrl.href)]);
  const parent = enrichment.parentIssue;
  if (parent != null) {
    const type = parent.type?.trim();
    const status = parent.status?.trim();
    rows.push([
      "Parent",
      relatedIssueLink(parent, jiraOrigin) +
        (type ? ` · ${plain(type)}` : "") +
        (status ? ` · ${plain(status)}` : "") +
        summarySuffix(parent.summary),
    ]);
  }
  const days = enrichment.estimate?.workloadDays;
  const due = enrichment.estimate?.plannedFinishDate?.trim();
  const estimate = [
    days != null && Number.isFinite(days) ? `${days}d` : "",
    due ? `Due ${plain(due)}` : "",
  ]
    .filter(Boolean)
    .join(" · ");
  if (estimate) rows.push(["Estimate", estimate]);
  for (const [field, rawValue] of Object.entries(enrichment.displayFields ?? {})) {
    const value = typeof rawValue === "string" ? rawValue.trim() : "";
    if (field.trim() && value && value !== prdLink) rows.push([plain(field), plain(value)]);
  }

  const sections: string[] = [];
  if (rows.length > 0) {
    const cell = (text: string) => text.replaceAll("|", "\\|");
    sections.push(
      [
        "| Field | Value |",
        "| --- | --- |",
        ...rows.map(([field, value]) => `| ${cell(field)} | ${cell(value)} |`),
      ].join("\n"),
    );
  }
  const subtasks = enrichment.subtasks ?? [];
  if (subtasks.length > 0) {
    const items = subtasks.map((subtask) => {
      const status = oneLine(subtask.status ?? "");
      const assignee = subtask.assignee?.displayName?.trim() || subtask.assignee?.name?.trim();
      return `- ${relatedIssueLink(subtask, jiraOrigin)}${status ? ` · ${code(status)}` : ""}${
        assignee ? ` · ${plain(assignee)}` : ""
      }${summarySuffix(subtask.summary)}`;
    });
    sections.push(`**Subtasks (${subtasks.length})**`, items.join("\n"));
  }
  return sections.length === 0
    ? null
    : `${ENRICHMENT_START}\n\n---\n\n${sections.join("\n\n")}\n\n${ENRICHMENT_END}`;
}

const enrichmentBlock = new RegExp(`${ENRICHMENT_START}[\\s\\S]*?${ENRICHMENT_END}`, "gu");
const leadingBlankLines = /^(?:[ \t]*\r?\n)+/u;
const trailingBlankLines = /(?:\r?\n[ \t]*)+$/u;

export function stripEnrichmentMarkdown(body: string): string {
  const [first = "", ...parts] = body.split(enrichmentBlock);
  return parts.reduce((text, part) => {
    const before = text.replace(trailingBlankLines, "");
    const after = part.replace(leadingBlankLines, "");
    if (before === text && after === part) return text + part;
    if (before.trim() === "") return after;
    if (after.trim() === "") return before;
    return `${before}\n\n${after}`;
  }, first);
}

export function appendEnrichmentMarkdown(body: string, section: string | null): string {
  const description = stripEnrichmentMarkdown(body);
  if (section === null) return description;
  return description.trim() === ""
    ? section
    : `${description.replace(trailingBlankLines, "")}\n\n${section}`;
}
