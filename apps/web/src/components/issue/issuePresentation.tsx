import type { IssueKind, IssueState, IssueTrackerKind, IssueType } from "@t3tools/contracts/issue";
import { sourceControlClients } from "@t3tools/client-runtime/source-control-clients";
import {
  BookmarkIcon,
  BugIcon,
  CircleCheckIcon,
  CircleDotIcon,
  CircleSlashIcon,
  CornerDownRightIcon,
  SquareCheckIcon,
  TicketIcon,
  ZapIcon,
} from "lucide-react";

import { cn } from "~/lib/utils";
import { JiraIcon, LinearIcon, type Icon } from "~/components/Icons";
import { getSourceControlPresentationForKind } from "~/sourceControlPresentation";

import { Tooltip, TooltipPopup, TooltipTrigger } from "../ui/tooltip";
import { PULL_REQUEST_STATE_PRESENTATION } from "../pullRequest/pullRequestIcons";

export const IssueGlyph = { issue: CircleDotIcon } as const;

/** Name and mark per standalone tracker kind; one missing here falls back to its kind and a ticket. */
const STANDALONE_TRACKERS: Partial<Record<string, { providerName: string; Icon: Icon }>> = {
  linear: { providerName: "Linear", Icon: LinearIcon },
  jira: { providerName: "Jira", Icon: JiraIcon },
};

/** A git host's tracker wears the host's own icon and name; a standalone tracker wears its kind. */
export function issueTrackerPresentation(tracker: IssueTrackerKind | string) {
  if (sourceControlClients.find(tracker) !== undefined) {
    return getSourceControlPresentationForKind(tracker);
  }
  return STANDALONE_TRACKERS[tracker] ?? { providerName: tracker, Icon: TicketIcon };
}

const ISSUE_KIND_ICON: Readonly<Record<IssueKind, typeof CircleDotIcon>> = {
  task: SquareCheckIcon,
  subtask: CornerDownRightIcon,
  story: BookmarkIcon,
  bug: BugIcon,
  epic: ZapIcon,
};

/**
 * Open and completed borrow the ink the pull-request states use for open and merged, so green
 * and violet mean the same thing on both pages; closed any other way than completed wears a
 * draft's grey, because work that stopped must not look like work that finished. The tracker's own state name is the label,
 * so a workflow tracker's "In Review" reads as itself.
 */
export function issueStatePresentation(state: IssueState, type?: IssueType) {
  const label = type ? `${type.name} · ${state.name}` : state.name;
  if (state.category === "open") {
    return {
      ...PULL_REQUEST_STATE_PRESENTATION.open,
      label,
      Icon: type?.kind ? ISSUE_KIND_ICON[type.kind] : CircleDotIcon,
    };
  }
  if (state.closeReason !== undefined && state.closeReason !== "completed") {
    return {
      ...PULL_REQUEST_STATE_PRESENTATION.draft,
      label,
      Icon: CircleSlashIcon,
    };
  }
  return {
    ...PULL_REQUEST_STATE_PRESENTATION.merged,
    label,
    Icon: CircleCheckIcon,
  };
}

export function IssueStateGlyph({
  state,
  type,
  className,
}: {
  state: IssueState;
  type?: IssueType | undefined;
  className?: string;
}) {
  const presentation = issueStatePresentation(state, type);
  return (
    <Tooltip>
      {/* The list row is itself a button, so the trigger stays a span. */}
      <TooltipTrigger render={<span className="inline-flex shrink-0" />}>
        <presentation.Icon
          role="img"
          aria-label={presentation.label}
          className={cn("size-4 shrink-0", presentation.toneClassName, className)}
        />
      </TooltipTrigger>
      <TooltipPopup>{presentation.label}</TooltipPopup>
    </Tooltip>
  );
}
