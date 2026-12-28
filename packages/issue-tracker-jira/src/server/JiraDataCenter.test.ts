import { describe, expect, it } from "@effect/vitest";
import * as ConfigProvider from "effect/ConfigProvider";
import * as Context from "effect/Context";
import * as Deferred from "effect/Deferred";
import * as Effect from "effect/Effect";
import * as Fiber from "effect/Fiber";
import * as Layer from "effect/Layer";
import * as FetchHttpClient from "effect/http/FetchHttpClient";
import * as HttpClient from "effect/http/HttpClient";
import * as HttpClientResponse from "effect/http/HttpClientResponse";
import * as TestClock from "effect/testing/TestClock";
import type {
  IssueTrackerCredential,
  StandaloneIssueTrackerApi,
} from "@t3tools/source-control-core/server/IssueTracker";
import * as IssueTrackerHost from "@t3tools/source-control-core/server/IssueTrackerHost";

import * as JiraApi from "./JiraApi.ts";
import { ENRICHMENT_END, ENRICHMENT_START } from "./JiraEnrichment.ts";
import * as JiraIssueTracker from "./JiraIssueTracker.ts";

const SERVER = "https://jira.corp/jira";
const STORED: IssueTrackerCredential = { token: "pat", fields: { site: `${SERVER}/` } };

const user = (name: string, displayName = name) => ({ name, key: `JIRAUSER-${name}`, displayName });
const status = (name: string, category: string) => ({ name, statusCategory: { key: category } });

const issue = (key: string, fields: Record<string, unknown> = {}, extra = {}) => ({
  id: "10001",
  key,
  fields: {
    summary: `Issue ${key}`,
    status: status("In Progress", "indeterminate"),
    resolution: null,
    resolutiondate: null,
    created: "2026-07-01T10:00:00.000+0000",
    updated: "2026-07-02T10:00:00.000+0200",
    reporter: user("julius", "Julius"),
    assignee: user("theo", "Theo"),
    labels: ["bug"],
    description: "h2. Why\nIt is *broken*.",
    ...fields,
  },
  ...extra,
});

interface Seen {
  readonly route: string;
  readonly origin: string;
  readonly query: URLSearchParams;
  readonly authorization: string | undefined;
  readonly accept: string | undefined;
  readonly redirect: RequestRedirect | undefined;
  readonly body: Record<string, unknown> | null;
}

type Answer = unknown | Response;

/** Answers each route (`GET /issue/PROJ-1`, below `/rest/api/2`) as Data Center would. */
function fakeDataCenter(
  answers: Record<string, (seen: Seen) => Answer>,
  stored: IssueTrackerCredential = STORED,
) {
  const requests: Seen[] = [];
  const http = Layer.succeed(
    HttpClient.HttpClient,
    HttpClient.make((request, _url, _signal, fiber) =>
      Effect.sync(() => {
        const url = new URL(request.url);
        for (const [key, value] of request.urlParams.params) {
          if (typeof value === "string") url.searchParams.append(key, value);
        }
        const body = request.body;
        const seen: Seen = {
          route: `${request.method} ${url.pathname.replace(/^.*?\/rest\/api\/2/, "") || url.pathname}`,
          origin: `${url.origin}${url.pathname.split(/\/(?:rest\/api|api\/jira\/issues)\//u)[0]}`,
          query: url.searchParams,
          authorization: request.headers.authorization,
          accept: request.headers.accept,
          redirect: Context.getOrUndefined(fiber.context, FetchHttpClient.RequestInit)?.redirect,
          body: body._tag === "Uint8Array" ? JSON.parse(new TextDecoder().decode(body.body)) : null,
        };
        requests.push(seen);
        const answer = answers[seen.route]?.(seen);
        const response =
          answer instanceof Response
            ? answer
            : answers[seen.route] === undefined
              ? Response.json({ errorMessages: [`No answer for ${seen.route}`] }, { status: 400 })
              : answer === undefined
                ? new Response(null, { status: 204 })
                : Response.json(answer);
        return HttpClientResponse.fromWeb(request, response);
      }),
    ),
  );
  const host = Layer.succeed(
    IssueTrackerHost.IssueTrackerHost,
    IssueTrackerHost.IssueTrackerHost.of({
      credentials: { get: () => Effect.succeedSome(stored) },
    }),
  );
  const tracker = JiraIssueTracker.make.pipe(
    Effect.map(
      (api) =>
        api as StandaloneIssueTrackerApi &
          Required<
            Pick<
              StandaloneIssueTrackerApi,
              "create" | "comment" | "update" | "setState" | "listCandidates"
            >
          >,
    ),
    Effect.provide(JiraApi.layer.pipe(Layer.provide(Layer.merge(http, host)))),
  );
  return { tracker, requests };
}

const target = { cwd: "/w/web", host: "atlassian.net", scope: "PROJ" };
const listInput = {
  ...target,
  state: "open",
  involvement: "all",
  viewer: "Julius",
  limit: 2,
  sort: "updated",
} as const;

describe("JiraIssueTracker on Data Center", () => {
  it("recognises an issue link on the server, after its context path", () => {
    const parse = (url: string) => JiraIssueTracker.parseJiraIssueUrl(new URL(url));
    expect(parse("https://jira.acme.test/browse/PROJ-1")).toEqual({
      host: "atlassian.net",
      workspace: "jira.acme.test",
      scope: "PROJ",
      key: "PROJ-1",
    });
    expect(parse("https://acme.test:8443/jira/browse/PROJ-12?focusedCommentId=3")).toMatchObject({
      workspace: "acme.test:8443/jira",
      key: "PROJ-12",
    });
    // Two installations behind one host are different workspaces.
    expect(parse("https://acme.test/jira-a/browse/PROJ-1")?.workspace).toBe("acme.test/jira-a");
    expect(parse("https://acme.test/jira-b/browse/PROJ-1")?.workspace).toBe("acme.test/jira-b");
    expect(parse("https://acme.atlassian.net/browse/ENG-7")).toMatchObject({
      workspace: "acme.atlassian.net",
      key: "ENG-7",
    });
    expect(parse("http://jira.acme.test/browse/PROJ-1")).toEqual({
      host: "atlassian.net",
      workspace: "jira.acme.test",
      scope: "PROJ",
      key: "PROJ-1",
    });
    expect(parse("http://192.0.2.10:8080/browse/PROJ-12")).toEqual({
      host: "atlassian.net",
      workspace: "192.0.2.10:8080",
      scope: "PROJ",
      key: "PROJ-12",
    });
    expect(parse("ftp://jira.acme.test/browse/PROJ-1")).toBeNull();
    expect(parse("https://jira.acme.test/browse/PROJ-1/edit")).toBeNull();
  });

  it.effect("vets a token against the server it names, sending it as a bearer", () =>
    Effect.gen(function* () {
      const { tracker, requests } = fakeDataCenter({
        "GET /serverInfo": () => ({ version: "8.21.0", versionNumbers: [8, 21, 0] }),
        "GET /myself": () => user("julius", "Julius"),
        "GET /project": () => [
          { key: "PROJ", name: "Project" },
          { key: "OPS", name: "Operations" },
        ],
      });
      const api = yield* tracker;
      const probe = yield* api.probeCredential({
        token: "pat_new",
        fields: { site: "https://other.corp:8443/jira/" },
      });
      expect(probe).toEqual({
        account: "Julius",
        workspace: "other.corp:8443/jira",
        scopes: [
          { key: "PROJ", name: "Project" },
          { key: "OPS", name: "Operations" },
        ],
      });
      expect(
        Object.fromEntries(requests.map((request) => [request.route, request.authorization])),
      ).toEqual({
        "GET /serverInfo": undefined,
        "GET /myself": "Bearer pat_new",
        "GET /project": "Bearer pat_new",
      });
      expect(new Set(requests.map((request) => request.origin))).toEqual(
        new Set(["https://other.corp:8443/jira"]),
      );
    }),
  );

  it.effect("names the version when a server is too old for access tokens", () =>
    Effect.gen(function* () {
      const { tracker, requests } = fakeDataCenter({
        // Jira marks a request sent without the token as anonymous.
        "GET /serverInfo": () =>
          Response.json(
            { version: "8.13.5", versionNumbers: [8, 13, 5] },
            { headers: { "x-ausername": "anonymous" } },
          ),
        "GET /myself": () => new Response(null, { status: 401 }),
        "GET /project": () => new Response(null, { status: 401 }),
      });
      const api = yield* tracker;
      const refused = yield* api.probeCredential(STORED).pipe(Effect.flip);
      expect(refused.detail).toBe(
        "Jira 8.13.5 has no personal access tokens. T3 Code needs Jira Data Center 8.14 or later.",
      );
      // No signed request goes out first, so its 401 cannot hide the version.
      expect(requests.map((request) => request.route)).toEqual(["GET /serverInfo"]);
    }),
  );

  it.effect("sends every call of the saved account to its server's v2 routes", () =>
    Effect.gen(function* () {
      const { tracker, requests } = fakeDataCenter({
        "GET /user/search": () => [user("theo", "Theo")],
        "POST /search": () => ({ total: 0, issues: [] }),
      });
      const api = yield* tracker;
      yield* api.listIssues({ ...listInput, assignee: "Theo" });
      expect(
        requests.map((request) => [request.route, request.origin, request.authorization]),
      ).toEqual([
        ["GET /user/search", SERVER, "Bearer pat"],
        ["POST /search", SERVER, "Bearer pat"],
      ]);
      expect(requests[0]?.query.get("username")).toBe("Theo");
    }),
  );

  it.effect("vets a plain http self-hosted server URL with port", () =>
    Effect.gen(function* () {
      const { tracker, requests } = fakeDataCenter({
        "GET /serverInfo": () => ({ version: "8.22.0", versionNumbers: [8, 22, 0] }),
        "GET /myself": () => user("julius", "Julius"),
        "GET /project": () => [{ key: "PROJ", name: "Project" }],
      });
      const api = yield* tracker;
      const probe = yield* api.probeCredential({
        token: "pat_http",
        fields: { site: "http://192.0.2.10:8080/" },
      });
      expect(probe).toEqual({
        account: "Julius",
        workspace: "192.0.2.10:8080",
        scopes: [{ key: "PROJ", name: "Project" }],
      });
      expect(new Set(requests.map((request) => request.origin))).toEqual(
        new Set(["http://192.0.2.10:8080"]),
      );
      // `-` stands in for a blank email on older clients whose credential form requires every field.
      const withPlaceholder = yield* api.probeCredential({
        token: "pat_http",
        fields: { site: "http://192.0.2.10:8080/", email: "-" },
      });
      expect(withPlaceholder.workspace).toBe("192.0.2.10:8080");
    }),
  );

  it.effect("refuses a Data Center connection it cannot reach with a bearer", () =>
    Effect.gen(function* () {
      const { tracker, requests } = fakeDataCenter({});
      const api = yield* tracker;
      for (const site of ["jira.corp", "ftp://jira.corp", "https://user:pw@jira.corp", ""]) {
        const refused = yield* api
          .probeCredential({ token: "t", fields: { site } })
          .pipe(Effect.flip);
        expect(refused.reason).toBe("unauthenticated");
      }
      // A Cloud site without its account email would be sent a bearer it does not read.
      const cloud = yield* api
        .probeCredential({ token: "t", fields: { site: "https://acme.atlassian.net" } })
        .pipe(Effect.flip);
      expect(cloud.detail).toBe("Jira Cloud needs the account email.");
      expect(requests).toHaveLength(0);
    }),
  );

  it.effect("lists a page by offset, leaving comments out and not validating the query", () =>
    Effect.gen(function* () {
      const { tracker } = fakeDataCenter({
        "GET /user/search": () => [user("theo", "Theo")],
        "POST /search": ({ body }) => {
          expect(body).toMatchObject({ startAt: 4, maxResults: 2, validateQuery: false });
          expect(body?.["fields"]).not.toContain("comment");
          expect(body?.["jql"]).toBe(
            'project = "PROJ" AND statusCategory != Done AND assignee = "theo" ' +
              'AND (text ~ "7" OR key = "PROJ-7") ORDER BY updated DESC',
          );
          return {
            total: 10,
            issues: [
              issue("PROJ-2"),
              issue("PROJ-1", {
                status: status("Done", "done"),
                resolution: { name: "Fixed" },
                resolutiondate: "2026-07-03T08:00:00.000+0000",
                assignee: null,
              }),
            ],
          };
        },
      });
      const api = yield* tracker;
      const page = yield* api.listIssues({
        ...listInput,
        assignee: "Theo",
        query: "7",
        cursor: "4",
      });
      expect(page.nextCursor).toBe("6");
      expect(page.items[0]).toEqual({
        key: "PROJ-2",
        displayKey: "PROJ-2",
        title: "Issue PROJ-2",
        url: `${SERVER}/browse/PROJ-2`,
        author: { login: "Julius", name: "Julius", avatarUrl: null },
        state: { category: "open", name: "In Progress" },
        createdAt: "2026-07-01T10:00:00.000Z",
        updatedAt: "2026-07-02T08:00:00.000Z",
        closedAt: null,
        assignees: [{ login: "Theo", name: "Theo", avatarUrl: null }],
        labels: [{ name: "bug", color: null }],
        commentCount: 0,
      });
      expect(page.items[1]).toMatchObject({
        state: { category: "closed", name: "Done" },
        closedAt: "2026-07-03T08:00:00.000Z",
        assignees: [],
      });
    }),
  );

  it.effect("ends the listing on the last page", () =>
    Effect.gen(function* () {
      const { tracker } = fakeDataCenter({
        "POST /search": () => ({ total: 1, issues: [issue("PROJ-1")] }),
      });
      const api = yield* tracker;
      const page = yield* api.listIssues({ ...listInput, state: "all" });
      expect(page.nextCursor).toBeNull();
    }),
  );

  it.effect(
    "applies configured custom assignee fields and excluded open statuses on Data Center",
    () =>
      Effect.gen(function* () {
        const seenJql: string[] = [];
        const { tracker } = fakeDataCenter({
          "GET /user/search": () => [user("theo", "Theo")],
          "POST /search": ({ body }) => {
            seenJql.push(String(body?.["jql"] ?? ""));
            return { total: 0, issues: [] };
          },
        });
        const api = yield* tracker.pipe(
          Effect.provide(
            ConfigProvider.layer(
              ConfigProvider.fromEnv({
                env: {
                  T3CODE_JIRA_EXTRA_ASSIGNEE_FIELDS:
                    "cf[10001], customfield_10002, invalid field, cf[10001]",
                  T3CODE_JIRA_EXCLUDE_STATUSES: "Archived",
                },
              }),
            ),
          ),
        );
        yield* api.listIssues({ ...listInput, involvement: "assigned", assignee: "Theo" });
        expect(seenJql[0]).toBe(
          'project = "PROJ" AND statusCategory != Done AND status != "Archived" ' +
            "AND (assignee = currentUser() OR cf[10001] in (currentUser()) OR cf[10002] in (currentUser())) " +
            'AND (assignee = "theo" OR cf[10001] in ("theo") OR cf[10002] in ("theo")) ' +
            "ORDER BY updated DESC",
        );
        yield* api.listIssues({ ...listInput, state: "closed", involvement: "assigned" });
        expect(seenJql[1]).toBe(
          'project = "PROJ" AND statusCategory = Done ' +
            "AND (assignee = currentUser() OR cf[10001] in (currentUser()) OR cf[10002] in (currentUser())) " +
            "ORDER BY updated DESC",
        );
      }),
  );

  it.effect(
    "maps issue types, optional title type prefixes with safe edits, and caches bearer-fetched avatars",
    () =>
      Effect.gen(function* () {
        const pngBytes = new Uint8Array([137, 80, 78, 71]);
        const svgText = "<svg xmlns='http://www.w3.org/2000/svg'/>";
        let avatarFetches = 0;
        let savedSummary: unknown;
        const { tracker, requests } = fakeDataCenter({
          "POST /search": () => ({
            total: 2,
            issues: [
              issue("PROJ-1", {
                issuetype: { name: "Story", subtask: false },
                reporter: {
                  ...user("julius", "Julius"),
                  avatarUrls: {
                    "48x48": "https://www.gravatar.com/avatar/abc?d=mm&s=48",
                  },
                },
                assignee: {
                  ...user("theo", "Theo"),
                  avatarUrls: {
                    "48x48": `${SERVER}/secure/useravatar?ownerId=theo&avatarId=101`,
                  },
                },
              }),
              issue("PROJ-2", {
                issuetype: { name: "Sub-task", subtask: true },
                reporter: {
                  ...user("anton", "Anton"),
                  avatarUrls: {
                    "48x48": `${SERVER}/secure/useravatar?avatarId=102`,
                  },
                },
                assignee: {
                  ...user("anon", "Anon"),
                  avatarUrls: {
                    "48x48": `${SERVER}/secure/useravatar?ownerId=anon&avatarId=103`,
                  },
                },
              }),
            ],
          }),
          "GET /issue/PROJ-2": () =>
            issue("PROJ-2", {
              issuetype: { name: "Sub-task", subtask: true },
            }),
          "PUT /issue/PROJ-2": ({ body }) => {
            savedSummary = (body?.["fields"] as Record<string, unknown> | undefined)?.["summary"];
            return undefined;
          },
          "GET /jira/secure/useravatar": ({ query, authorization }) => {
            avatarFetches += 1;
            expect(authorization).toBe("Bearer pat");
            if (query.get("avatarId") === "101") {
              return new Response(pngBytes, {
                status: 200,
                headers: { "content-type": "image/png; charset=UTF-8" },
              });
            }
            if (query.get("avatarId") === "102") {
              return new Response(svgText, {
                status: 200,
                headers: { "content-type": "image/svg+xml; charset=UTF-8" },
              });
            }
            return new Response(pngBytes, {
              status: 200,
              headers: { "content-type": "image/png", "x-ausername": "anonymous" },
            });
          },
        });
        const api = yield* tracker.pipe(
          Effect.provide(
            ConfigProvider.layer(
              ConfigProvider.fromEnv({
                env: { T3CODE_JIRA_DISPLAY_TYPE_PREFIX: "true" },
              }),
            ),
          ),
        );
        const first = yield* api.listIssues(listInput);
        expect(first.items.map((item) => [item.displayKey, item.title, item.type])).toEqual([
          ["PROJ-1", "[Story] Issue PROJ-1", { name: "Story", kind: "story" }],
          ["PROJ-2", "[↳Sub-task] Issue PROJ-2", { name: "Sub-task", kind: "subtask" }],
        ]);
        expect(first.items[0]?.author?.avatarUrl).toBeNull();
        expect(first.items[0]?.assignees[0]?.avatarUrl).toBe(
          `data:image/png;base64,${Buffer.from(pngBytes).toString("base64")}`,
        );
        expect(first.items[1]?.author?.avatarUrl).toBe(
          `data:image/svg+xml;base64,${Buffer.from(svgText).toString("base64")}`,
        );
        expect(first.items[1]?.assignees[0]?.avatarUrl).toBeNull();
        expect(avatarFetches).toBe(3);

        // Editing a prefixed title strips the synthetic prefix before writing back to Jira.
        yield* api.update({ ...target, key: "PROJ-2", title: "[↳Sub-task] Renamed PROJ-2" });
        expect(savedSummary).toBe("Renamed PROJ-2");

        // Repeat list hits the avatar cache without re-fetching images.
        yield* api.listIssues(listInput);
        expect(avatarFetches).toBe(3);
        expect(requests.some((request) => request.origin.includes("gravatar"))).toBe(false);
      }),
  );

  it.effect("reads an issue in markdown with its moves, changelog and comments", () =>
    Effect.gen(function* () {
      const { tracker } = fakeDataCenter({
        "GET /myself": () => user("julius", "Julius"),
        "GET /issue/PROJ-7": ({ query }) => {
          expect(query.get("expand")).toBe("transitions,transitions.fields,changelog");
          return issue(
            "PROJ-7",
            {},
            {
              transitions: [
                { id: "31", name: "Finish", to: status("Done", "done") },
                { id: "11", name: "Back", to: status("To Do", "new") },
              ],
              changelog: {
                histories: [
                  {
                    id: "h1",
                    author: user("theo", "Theo"),
                    created: "2026-07-02T09:00:00.000+0000",
                    items: [
                      { field: "status", fromString: "In Progress", toString: "Done" },
                      { field: "resolution", fromString: null, toString: "Fixed" },
                      { field: "labels", fromString: "old bug", toString: "bug new" },
                      { field: "assignee", fromString: "Julius", toString: "Theo" },
                    ],
                  },
                ],
              },
            },
          );
        },
        "GET /mypermissions": ({ query }) => {
          expect(query.get("issueKey")).toBe("PROJ-7");
          return {
            permissions: {
              TRANSITION_ISSUES: { havePermission: true },
              ADD_COMMENTS: { havePermission: true },
              EDIT_ISSUES: { havePermission: false },
              ASSIGN_ISSUES: { havePermission: true },
            },
          };
        },
        "GET /issue/PROJ-7/comment": ({ query }) => {
          expect(query.get("orderBy")).toBe("-created");
          return {
            total: 51,
            comments: [
              {
                id: "c9",
                author: user("theo", "Theo"),
                created: "2026-07-02T11:00:00.000+0000",
                body: "See {{code}} and [docs|https://docs.test/a]",
              },
            ],
          };
        },
      });
      const api = yield* tracker;
      const detail = yield* api.getIssue({ ...target, key: "proj-7" });
      // A link resolves only when the issue's own URL names the server the link does.
      expect(JiraIssueTracker.parseJiraIssueUrl(new URL(detail.url))?.workspace).toBe(
        "jira.corp/jira",
      );
      expect(detail).toMatchObject({
        key: "PROJ-7",
        body: "## Why\nIt is **broken**.",
        viewer: "Julius",
        commentCount: 51,
        commentsCursor: "1",
        states: [
          { category: "open", name: "To Do" },
          { category: "open", name: "In Progress" },
          { category: "closed", name: "Done" },
        ],
        viewerPermissions: {
          setState: true,
          comment: true,
          edit: false,
          labels: false,
          assignees: true,
        },
        comments: [
          {
            id: "c9",
            body: "See `code` and [docs](https://docs.test/a)",
            url: `${SERVER}/browse/PROJ-7?focusedCommentId=c9`,
          },
        ],
      });
      expect(detail.events.map((event) => [event.kind, event.detail])).toEqual([
        ["closed", "Done"],
        ["labeled", "new"],
        ["unlabeled", "old"],
        ["unassigned", "Julius"],
        ["assigned", "Theo"],
      ]);
    }),
  );

  it.effect(
    "moves an issue by a transition the transitions route offers, filling a resolution",
    () =>
      Effect.gen(function* () {
        const field = (required: boolean, name: string, allowedValues?: unknown) => ({
          required,
          name,
          hasDefaultValue: false,
          allowedValues,
        });
        const { tracker, requests } = fakeDataCenter({
          "GET /issue/PROJ-7": () => issue("PROJ-7"),
          "GET /issue/PROJ-7/transitions": ({ query }) => {
            expect(query.get("expand")).toBe("transitions.fields");
            return {
              transitions: [
                {
                  id: "31",
                  name: "Resolve",
                  to: status("Done", "done"),
                  fields: { resolution: field(true, "Resolution", [{ name: "Fixed" }, null, "x"]) },
                },
                {
                  id: "41",
                  name: "Close",
                  to: status("Closed", "done"),
                  fields: { fixVersions: field(true, "Fix versions") },
                },
              ],
            };
          },
          "POST /issue/PROJ-7/transitions": () => undefined,
        });
        const api = yield* tracker;
        yield* api.setState({ ...target, key: "PROJ-7", state: "Done" });
        expect(requests.at(-1)?.body).toEqual({
          transition: { id: "31" },
          fields: { resolution: { name: "Fixed" } },
        });

        const asked = yield* api
          .setState({ ...target, key: "PROJ-7", state: "Closed" })
          .pipe(Effect.flip);
        expect(asked.detail).toContain("asks for Fix versions");
        const refused = yield* api
          .setState({ ...target, key: "PROJ-7", state: "To Do" })
          .pipe(Effect.flip);
        expect(refused.detail).toBe(
          'This issue\'s workflow has no move to "To Do" from "In Progress".',
        );
      }),
  );

  it.effect("files and edits in wiki markup, addressing a person by login", () =>
    Effect.gen(function* () {
      const { tracker, requests } = fakeDataCenter({
        "GET /issue/createmeta/PROJ/issuetypes": ({ query }) =>
          query.get("startAt") === "0"
            ? {
                values: [{ id: "5", name: "Sub-task", subtask: true }],
                isLast: false,
                total: 2,
              }
            : { values: [{ id: "3", name: "Task" }], isLast: true, total: 2 },
        "GET /user/assignable/search": ({ query }) => {
          if (query.get("issueKey") === "PROJ-9") {
            expect(query.get("project")).toBeNull();
            return query.get("username") === "theo"
              ? [user("theo", "Theo")]
              : [user("alex", "theo")];
          }
          expect(query.get("project")).toBe("PROJ");
          expect(query.get("issueKey")).toBeNull();
          expect(query.get("username")).toBe("");
          // Alex's display name is Theo's login, so only the exact login names Theo.
          return [user("alex", "theo"), user("julius", "Julius"), user("theo", "Theo")];
        },
        "POST /issue": () => ({ id: "1", key: "PROJ-9" }),
        "GET /issue/PROJ-9": () => issue("PROJ-9"),
        "GET /issue/PROJ-8": () =>
          issue("PROJ-8", { description: "{code:java|title=A.java}\nclass A {}\n{code}" }),
        "PUT /issue/PROJ-9": () => undefined,
        "POST /issue/PROJ-9/comment": () => ({ id: "c1" }),
      });
      const api = yield* tracker;
      const created = yield* api.create({
        ...target,
        title: "New",
        body: "## Plan\nSome **bold** text",
        labels: ["bug"],
        assignees: ["theo"],
      });
      expect(created).toEqual({
        key: "PROJ-9",
        displayKey: "PROJ-9",
        url: `${SERVER}/browse/PROJ-9`,
      });
      expect(requests.at(-1)?.body).toEqual({
        fields: {
          project: { key: "PROJ" },
          issuetype: { id: "3" },
          summary: "New",
          description: "h2. Plan\nSome *bold* text",
          labels: ["bug"],
          assignee: { name: "theo" },
        },
      });

      yield* api.update({ ...target, key: "PROJ-9", body: "_hi_", assignees: [] });
      expect(requests.at(-1)?.body).toEqual({
        fields: { description: "_hi_", assignee: { name: null } },
      });

      // An edit asks Jira in the issue's context, and an exact login beats an earlier display name.
      yield* api.update({ ...target, key: "PROJ-9", assignees: ["theo"] });
      expect(requests.at(-1)?.body).toEqual({ fields: { assignee: { name: "theo" } } });

      yield* api.comment({ ...target, key: "PROJ-9", body: "`x`" });
      expect(requests.at(-1)?.body).toEqual({ body: "{{x}}" });

      // Markdown keeps a code block's language, not its title, so that description stays as is.
      const lossy = yield* api
        .update({ ...target, key: "PROJ-8", body: "```java\nclass A {}\n```" })
        .pipe(Effect.flip);
      expect(lossy.operation).toBe("update");
      expect(requests.map((request) => request.route)).not.toContain("PUT /issue/PROJ-8");
    }),
  );

  it.effect("offers assignable people by login and the labels Jira suggests", () =>
    Effect.gen(function* () {
      const { tracker, requests } = fakeDataCenter({
        "GET /user/assignable/search": ({ query }) =>
          query.get("username") === "jordan" ? [user("jordan", "Jordan")] : [user("theo", "Theo")],
        "GET /jql/autocompletedata/suggestions": () => ({ results: [{ value: "bug" }] }),
      });
      const api = yield* tracker;
      const candidates = yield* api.listCandidates({ ...target });
      expect(candidates).toEqual({
        labels: [{ name: "bug", color: null, description: null }],
        assignees: [{ login: "Theo", name: "Theo", avatarUrl: null, id: "theo" }],
        assigneeSearch: true,
        truncated: true,
      });
      // A person search goes to Jira as `username`, which matches a login, name or email.
      expect(yield* api.listCandidates({ ...target, query: "jordan" })).toMatchObject({
        labels: [],
        assignees: [{ login: "Jordan", id: "jordan" }],
      });
      expect(requests.at(-1)?.query.get("username")).toBe("jordan");
    }),
  );

  describe("local Jira configuration", () => {
    const detailReads = {
      "GET /issue/PROJ-10": () => issue("PROJ-10"),
      "GET /issue/PROJ-10/comment": () => ({ total: 0, comments: [] }),
    };
    const bridgeRoute = "GET /api/jira/issues/PROJ-10";
    const bridge = "http://127.0.0.1:17637";
    const backup = "http://localhost:3000";
    const prd = "https://docs.example.test/prd";
    const fromEnv = (env: Record<string, string>) =>
      Effect.provide(ConfigProvider.layer(ConfigProvider.fromEnv({ env })));

    it.effect("tries the next loopback bridge and renders its data without sending Jira auth", () =>
      Effect.gen(function* () {
        const { tracker, requests } = fakeDataCenter({
          ...detailReads,
          "GET /issue/PROJ-10": () =>
            issue("PROJ-10", {
              description: `h2. Why\nIt is *broken*.\n\n${ENRICHMENT_START}\nStale data\n${ENRICHMENT_END}`,
            }),
          [bridgeRoute]: ({ origin }) =>
            origin === bridge
              ? Response.redirect("https://elsewhere.example.test", 302)
              : {
                  key: "proj-10",
                  jiraUrl: `${SERVER}/browse/PROJ-10`,
                  priority: "High",
                  prdLink: prd,
                  parentIssue: {
                    key: "PROJ-9",
                    jiraUrl: `${SERVER}/browse/PROJ-9?view=parent`,
                    type: "Epic",
                    status: "Open",
                    summary: "Release plan",
                  },
                  estimate: { workloadDays: 3, plannedFinishDate: "2026-12-09" },
                  displayFields: {
                    Area: " Search | Indexing\nPipeline ",
                    Duplicate: prd,
                    Count: 5,
                  },
                  subtasks: [
                    {
                      key: "PROJ-11",
                      jiraUrl: "https://elsewhere.example.test/browse/PROJ-11",
                      status: "Ready",
                      assignee: { displayName: "Review Team" },
                      summary: "Review plan",
                    },
                    { key: "PROJ-12", assignee: { name: "review" } },
                  ],
                },
        });
        const api = yield* tracker.pipe(
          fromEnv({ T3CODE_JIRA_ENRICHMENT_URL: `${bridge}///,${bridge},${backup}` }),
        );
        const detail = yield* api.getIssue({ ...target, key: "PROJ-10" });
        expect(detail.body).toBe(
          [
            "## Why\nIt is **broken**.",
            ENRICHMENT_START,
            "---",
            [
              "| Field | Value |",
              "| --- | --- |",
              "| Priority | High |",
              `| PRD | [Open PRD](${prd}) |`,
              `| Parent | [PROJ-9](${SERVER}/browse/PROJ-9?view=parent) · Epic · Open - Release plan |`,
              "| Estimate | 3d · Due 2026-12-09 |",
              "| Area | Search \\| Indexing Pipeline |",
            ].join("\n"),
            "**Subtasks (2)**",
            [
              `- [PROJ-11](${SERVER}/browse/PROJ-11) · \`Ready\` · Review Team - Review plan`,
              `- [PROJ-12](${SERVER}/browse/PROJ-12) · review`,
            ].join("\n"),
            ENRICHMENT_END,
          ].join("\n\n"),
        );
        expect(
          requests
            .filter((request) => request.route === bridgeRoute)
            .map(({ origin, query, authorization, accept, redirect }) => ({
              origin,
              query: query.toString(),
              authorization,
              accept,
              redirect,
            })),
        ).toEqual(
          [bridge, backup].map((origin) => ({
            origin,
            query: "trackView=0",
            authorization: undefined,
            accept: "application/json",
            redirect: "manual",
          })),
        );
      }),
    );

    it.effect("ignores untrusted bridge URLs and responses for other Jira sites or issues", () =>
      Effect.gen(function* () {
        const ipv6Bridge = "http://[::1]:17637";
        const { tracker, requests } = fakeDataCenter({
          ...detailReads,
          [bridgeRoute]: ({ origin }) => ({
            key: origin === ipv6Bridge ? "PROJ-99" : "PROJ-10",
            jiraUrl:
              origin === bridge
                ? `${SERVER}-other/browse/PROJ-10`
                : origin === backup
                  ? "https://elsewhere.example.test/jira/browse/PROJ-10"
                  : `${SERVER}/browse/PROJ-99`,
            priority: "High",
          }),
        });
        const api = yield* tracker.pipe(
          fromEnv({
            T3CODE_JIRA_ENRICHMENT_URL: [
              "https://bridge.example.test",
              `${bridge}?ignored=true`,
              `${bridge}#`,
              "http://user:password@localhost:17637",
              bridge,
              backup,
              ipv6Bridge,
            ].join(","),
          }),
        );
        const detail = yield* api.getIssue({ ...target, key: "PROJ-10" });
        expect(detail.body).toBe("## Why\nIt is **broken**.");
        expect(
          requests.filter(({ route }) => route === bridgeRoute).map(({ origin }) => origin),
        ).toEqual([bridge, backup, ipv6Bridge]);
      }),
    );

    it.effect("reads the Jira description when bridge JSON is invalid or times out", () =>
      Effect.gen(function* () {
        const readingBody = yield* Deferred.make<ReadableStreamDefaultController<Uint8Array>>();
        const stalled = new ReadableStream<Uint8Array>(
          {
            pull: (controller) => {
              Deferred.doneUnsafe(readingBody, Effect.succeed(controller));
            },
          },
          { highWaterMark: 0 },
        );
        const { tracker } = fakeDataCenter({
          ...detailReads,
          [bridgeRoute]: ({ origin }) =>
            origin === bridge ? new Response("Not JSON", { status: 200 }) : new Response(stalled),
        });
        const api = yield* tracker.pipe(
          fromEnv({ T3CODE_JIRA_ENRICHMENT_URL: `${bridge},${backup}` }),
        );
        const pending = yield* Effect.forkChild(api.getIssue({ ...target, key: "PROJ-10" }));
        const controller = yield* Deferred.await(readingBody);
        yield* TestClock.adjust(1_200);
        const detail = yield* Fiber.join(pending);
        controller.close();
        expect(detail.body).toBe("## Why\nIt is **broken**.");
      }),
    );

    it.effect("strips generated blocks before writing a Jira description", () =>
      Effect.gen(function* () {
        const { tracker, requests } = fakeDataCenter({
          ...detailReads,
          "PUT /issue/PROJ-10": () => undefined,
        });
        const api = yield* tracker;
        const block = `${ENRICHMENT_START}\n\n---\n\n| Priority | High |\n\n${ENRICHMENT_END}`;
        yield* api.update({
          ...target,
          key: "PROJ-10",
          body: `## Updated\n\n${block}\n\nSome **text**.\n\n${block}\n\n`,
        });
        expect(requests.at(-1)?.body).toEqual({
          fields: { description: "h2. Updated\n\nSome *text*." },
        });
      }),
    );

    it.effect("applies configured colors to native labels in lists, details, and candidates", () =>
      Effect.gen(function* () {
        const labels = ["Bug", "review", "unmapped", "invalid"];
        const labeled = issue("PROJ-10", { labels });
        const { tracker } = fakeDataCenter({
          ...detailReads,
          "GET /issue/PROJ-10": () => labeled,
          "POST /search": () => ({ total: 1, issues: [labeled] }),
          "GET /jql/autocompletedata/suggestions": () => ({
            results: labels.map((value) => ({ value })),
          }),
          "GET /user/assignable/search": () => [],
        });
        const api = yield* tracker.pipe(
          fromEnv({
            T3CODE_JIRA_LABEL_COLORS: " bug = #A1B2C3, REVIEW=FF7518, invalid=abc, absent=Fedcba",
          }),
        );
        const expected = [
          { name: "Bug", color: "a1b2c3" },
          { name: "review", color: "ff7518" },
          { name: "unmapped", color: null },
          { name: "invalid", color: null },
        ];
        expect((yield* api.listIssues(listInput)).items[0]?.labels).toEqual(expected);
        expect((yield* api.getIssue({ ...target, key: "PROJ-10" })).labels).toEqual(expected);
        expect((yield* api.listCandidates(target)).labels).toEqual(
          expected.map((label) => ({ ...label, description: null })),
        );
      }),
    );
  });

  describe("refusals", () => {
    const read = (answer: Answer) =>
      Effect.gen(function* () {
        const { tracker } = fakeDataCenter({ "GET /myself": () => answer });
        const api = yield* tracker;
        return yield* api.getViewer({ ...target }).pipe(Effect.flip);
      });

    it.effect("reads a rejected token however Jira or a proxy in front of it says so", () =>
      Effect.gen(function* () {
        for (const answer of [
          new Response("", { status: 401 }),
          // Several reasons arrive as one comma-separated value.
          new Response("", {
            status: 403,
            headers: { "x-seraph-loginreason": "OUT, AUTHENTICATION_DENIED" },
          }),
          new Response("{}", { status: 200, headers: { "x-ausername": "anonymous" } }),
          new Response("<html>Log in</html>", {
            status: 200,
            headers: { "content-type": "text/html; charset=utf-8" },
          }),
          new Response("", { status: 302, headers: { location: "https://sso.corp/login" } }),
        ]) {
          expect((yield* read(answer)).reason).toBe("unauthenticated");
        }
      }),
    );

    it.effect("keeps a permission refusal, a missing issue and a rate limit apart", () =>
      Effect.gen(function* () {
        const forbidden = yield* read(
          Response.json({ errorMessages: ["You do not have the permission."] }, { status: 403 }),
        );
        expect(forbidden).toMatchObject({
          reason: "failed",
          detail: "You do not have the permission.",
        });
        const missing = yield* read(Response.json({ errorMessages: ["Gone"] }, { status: 404 }));
        expect(missing).toMatchObject({ reason: "not-found", detail: "Gone" });
        const limited = yield* read(
          new Response("", { status: 429, headers: { "retry-after": "30" } }),
        );
        expect(limited.reason).toBe("rate-limited");
        expect(limited.retryAt).toBe(30_000);
      }),
    );

    it.effect("names where Jira moved to instead of following the redirect", () =>
      Effect.gen(function* () {
        const moved = yield* read(
          new Response("", {
            status: 301,
            headers: { location: "https://new.corp/jira/rest/api/2/myself" },
          }),
        );
        expect(moved.detail).toBe(
          "Jira moved to https://new.corp/jira. Connect with that address as the server URL.",
        );
        const movedHttp = yield* read(
          new Response("", {
            status: 301,
            headers: { location: "http://new.corp:8080/jira/rest/api/2/myself" },
          }),
        );
        expect(movedHttp.detail).toBe(
          "Jira moved to http://new.corp:8080/jira. Connect with that address as the server URL.",
        );
        const unusable = yield* read(
          new Response("", {
            status: 301,
            headers: { location: "ftp://new.corp/jira/rest/api/2/myself" },
          }),
        );
        expect(unusable.detail).toContain("cannot connect to");
        expect(unusable.detail).not.toContain("ftp://new.corp");
      }),
    );

    it.effect("reports a response it cannot read as a failure", () =>
      Effect.gen(function* () {
        const unreadable = yield* read(new Response("not json", { status: 200 }));
        expect(unreadable.reason).toBe("failed");
      }),
    );
  });
});
