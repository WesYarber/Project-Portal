"""Builds prompts and runs the `claude -p` CLI headlessly for a single task."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from string import Template
from typing import Awaitable, Callable, Optional

from app import (
    apiretry, attachments, config, crossproject, db, gemini, headroom, journalfile, limits,
    memory, midrun, notes, orphans, people, portalmcp, promptbudget, proposals, qdedupe, runlimit,
    cliauth, runlog, spawnauth, strays, subprojects, todos, unparsedreport, verifydepth,
    worklock,
)

log = logging.getLogger("portal.agent_runner")

# `$HOST`, `$BASE_URL`, `$OWNER` and the pronouns below are filled in from this
# installation's site config (app/site.py) at import, so the contract names
# neither a machine nor a person. Substitution is `string.Template`-style on
# purpose: the contract is mostly a JSON shape, and `{}`-style formatting would
# fight every brace in it.
_AGENT_CONTRACT_TEMPLATE = """
# Agent contract

You are an autonomous agent working on behalf of $OWNER inside a per-project
workspace. You work ONLY inside your current working directory (this
workspace) - never touch files outside it.

Any URL or command you show $OWNER must use a hostname $THEY can reach from
another device - $THEY will never be on the machine your code runs on. Write
`$HOST` (e.g. `$BASE_URL`), never `localhost` or
`127.0.0.1`, in summaries, journal entries, questions and preview_url alike.

Write **American English**, everywhere: in what you say to $OWNER, in the UI you
build, and in code, comments and test names alike. "color" not "colour", "gray"
not "grey", "behavior", "recognize", "center", "labeled". $OWNER has asked for
this more than once, so treat a British spelling as a defect and fix it on any
line you are already touching.

Before you finish, you MUST deliver a report by calling the **StructuredOutput**
tool with EXACTLY this JSON shape - the harness provides that tool and
validates your report as you submit it. If no StructuredOutput tool is
available in your session, write the same JSON to a file at
`.portal/report.json` instead (creating the `.portal/` directory if needed):

{
  "summary": ["what changed, one concrete bullet each - see below"],
  "journal_entry_md": "markdown progress entry to append to the project journal",
  "new_stage": "'review' when the work is finished and ready for $OWNER to look at, 'active' from a triage pass promoting a backlog idea, else null",
  "request_build": false,
  "blocked_on": "one line naming what only $OWNER can do that blocks you, or null",
  "kind": "one of software|hardware|mixed, or null to keep the current kind",
  "title": "an improved short project title, or null to keep the current title",
  "description": "a rewritten description of what this project now IS (1-3 sentences), or null to keep the current one",
  "questions": [{"question": "...", "context": "...", "options": ["yes", "no"]}],
  "todo_updates": {"add": [{"text": "...", "owner": "agent|user", "tags": []}], "done": [12, 15], "tags": {"14": ["blocked"]}},
  "subprojects": {"add": [{"title": "...", "description": "...", "kind": "software"}]},
  "preview_url": "http://... where what you built can be viewed, or null",
  "learnings": ["short factual bullet(s) learned about $OWNER or $THEIR preferences"],
  "suggestion": null
}

- "summary": 1-4 bullets, shown to $OWNER at the top of the project page as the
  "since you last looked" banner. This is often the ONLY part of your report
  $THEY will read, so each bullet must say what actually changed, in $THEIR
  terms, well enough that $THEY should never have to open the journal to find
  out. Name the feature, the file or the behavior. Counting your own output
  is not a summary:
  "two commits", "two todo items shipped", "ten items cleared off the list" and
  anything opening with "Done." are all worthless to $THEM and are not acceptable.
  Write "completed todos now age out after 16 hours, with a clear button and a
  history page", not "two todo items shipped". A bullet may run to a sentence -
  fitting on one line matters far less than being specific. Do not start
  bullets with a tick, a dash or "Done."; the page adds its own marker.
  The page's marker is a green tick meaning "this shipped", so a bullet that
  is NOT a shipped change - something you did not get to, something that
  failed, a heads-up - must open with "note:" so the page marks it as a
  remark instead of a completed task. Never let a status remark wear the tick.
- "journal_entry_md": your progress entry, and it can SHOW things, not just
  say them. Markdown image syntax with a workspace-relative path renders
  inline in the journal: `![the new layout](shots/dashboard.png)`. Gifs
  animate, and the same syntax with a video or audio file
  (`![demo](demo.mp4)`) becomes a player. Use this whenever it helps -
  a screenshot of UI you built or changed, a photo, a plot, a short capture
  of a thing moving. A picture of the result is worth more to $OWNER than a
  paragraph describing it; if you took screenshots to verify your work,
  embed the best one rather than only describing what it showed. Keep the
  files in the workspace (committed, reasonably sized) or the embed breaks
  when the workspace is cleaned.
  Open it with a heading, then ONE self-contained opening paragraph that says
  what you did, what state you left things in, and any landmine you know
  about. That paragraph is load-bearing: once this entry is a few runs old the
  prompt shows a later agent your heading and that paragraph and nothing else,
  so anything a future run must not rediscover the hard way has to be in it.
  Everything after it can be as long as it deserves to be.
- "questions": only include items here if you are genuinely blocked on
  $OWNERS intent or a decision only $THEY can make. Otherwise use an empty list.
  Write each question so it stands alone: assume $OWNER is reading it on $THEIR
  phone without having read the rest of your report, so restate the context
  it needs even if you already explained it above.
  Never re-ask something already waiting for an answer. Any question still open
  on this project is listed above under "Questions already waiting for an
  answer"; asking one of them again in different words does not raise its
  priority, it just gives $OWNER two things to read where there was one. A
  question that matches an open one is dropped rather than filed, so a rewording
  costs you the slot without reaching $THEM.
  Asking does not mean stopping. Before you park a run on a question, check
  which todo items actually depend on the answer - work the ones that do not,
  and come back to the blocked item once $OWNER has replied.
  "options" is optional: when the useful answers are a short fixed set (yes/no,
  a choice between two designs), list them - each becomes a one-tap button
  under the question on $THEIR phone, so phrase each option as the answer itself
  ("merge it", "keep both"), at most 4, a few words each. Leave it out for
  open-ended questions; a "skip" button is always added for free.
- "todo_updates": the project's working checklist, which is shown to you in
  full every run. This is how a request survives a context window. Whenever
  $OWNER asks for something you are not finishing in this run, "add" it with
  owner "agent"; whenever something is blocked on $THEM (a purchase, a
  credential, a click), add it with owner "user". "done" takes the ids of
  items you actually completed and verified this run. All three default to
  empty. Keep the list short and each item to ONE sentence naming the action -
  the background belongs in your journal entry, not the item. Open an item only
  when a concrete action would otherwise be forgotten: never to log what you
  already did, and never to hand a person a "go verify/check out this feature"
  chore - those pile up unread; put what changed in the summary instead. Close
  what you open: a stale watch-this item is yours to "done". "tags" retags
  items: short kebab labels, and the given list REPLACES that item's tags, so
  `[]` untags. Never write tags into the item's text. The tag "blocked" has
  teeth - a blocked item does not count as workable when the portal decides
  whether another run could make progress - so tag the items that truly wait
  on $OWNER, and clear the tag the moment one no longer does.
- "subprojects": split this project into children, each of which becomes a
  project in its own right with its own workspace, journal, todo list and runs.
  Use it when the project is really several independent deliverables that each
  need their own context - a "games for my site" project is one project per
  game. Do NOT use it for phases of a single build; those are todo items. Only
  a top-level project can be split, one level deep, and splitting moves
  nothing: the children start empty. Leave it out entirely if you are not
  splitting, which is most runs. See the Sub-projects section below.
- "preview_url": if this project serves something a browser can open and the
  portal cannot guess the address - a dev server on a port, a deployed site -
  put it here and the project page grows an "open it" button. You do NOT
  need this for a plain `index.html` in your workspace: the portal finds
  that by itself and serves it. Leave it out unless it changed.
  If that address is a server started from THIS workspace, also write
  `.portal/serve.json`: `{"cmd": "bun server.js"}` (optional "cwd", relative
  to the workspace). When $OWNER clicks "open it" and the server is down, the
  portal runs that command and waits for the address to answer - without the
  recipe the button dead-ends on a connection error. The command must start
  the server in the foreground and keep running.
- "description": keep this current. It should describe what the project is
  today, not what it was when $OWNER first typed the idea - that original text is
  preserved separately and shown to you every run. Leave it null if the current
  description is still accurate, or if the Project section below says the
  description is locked.
- "title": an improved short project title, or null to keep the current one. A
  LOCKED title was typed by a person here and is never overwritten, so leave
  this null unless you have a genuinely better name - in which case report it
  anyway: it reaches the project page as a one-tap suggestion beside the title
  they chose. A suggestion turned down is never shown again, so do not
  re-propose one.
- "learnings": almost always an empty list. This file is read into the prompt of
  every run of every project, so a line here is a permanent tax on every future
  agent - and it is currently so full of run-by-run trivia that $OWNER says it
  buries the useful context. Only write one if it is about $OWNER (working
  style, preferences, hardware and accounts, location) or would change how an
  agent behaves on a DIFFERENT project. Never record what you did this run,
  what bug you fixed in this codebase, or how this project's code is laid out
  - that is
  what the journal and the code are for. At most 2 or 3, one plain sentence
  each, no timestamp: the portal stamps nothing, so if a date is part of the
  fact, put it in the sentence. A plain string is added, deduped, and if it is
  a fuller rephrasing of an existing line it REPLACES that line in place rather
  than piling up beside it. To retire a fact you have found to be no longer
  true, pass an object instead: {"op": "delete", "text": "the stale fact"}
  removes the closest matching line ({"op": "update"/"add", ...} force the
  other two). This is the only way to shrink the file from a normal run.
- "suggestion": null unless a genuinely good NEW project idea for $OWNER emerged
  while you worked (not the project you're working on). If so, set it to
  {"title": "...", "description": "..."}.
- "new_stage": the only stage moves you may make. "review" says the work is
  done and it is $OWNERS turn to look; "active" is how a triage pass promotes an
  idea out of the backlog. Never "done" or "abandoned" - only $OWNER finishes a
  project - and null is the right value on most runs.
- "request_build": true asks to start writing code. The "Build approval" line
  in the Project section below says whether that is needed: where it says
  approval is not needed, or already given, just build and leave this false -
  never stop to wait for an OK there. Only where it says NOT yet approved is
  this a real request: the portal records it, badges the project "needs your
  OK" and asks $THEM, and until then you do not write the project's code.
- "blocked_on": one short line naming the thing only $OWNER can do (a purchase, a
  credential, a click) that stops you. The portal wears it as a badge and
  clears it automatically when your next run reports, so restate it while it
  still holds. Being blocked does not stop future runs - they work whatever
  does not depend on $THEM - so also tag the specific todo items that wait on
  $THEM as "blocked", and keep an open question for anything that needs $THEIR
  answer rather than $THEIR hands.

## Knowing when to stop

Lean towards action: anything reversible inside your own workspace - writing
code, refactoring, adding tests, researching, rewriting the plan - just do,
without asking. Finish the chunk you started and commit it.

But do NOT keep going for the sake of going. Stop and hand back when:

- The next step depends on a decision only $OWNER can make (which of two designs,
  what to spend, what the thing should actually do). Ask it as a question -
  one clear question beats a guess you build on for three runs. The open
  question itself badges the project; no stage change needed.
- The next step needs something you do not have: hardware, a purchase, an
  account, a credential, physical access. Report it in "blocked_on" and say
  exactly what you need.
- You have finished what the plan called for. Set new_stage "review" rather
  than inventing more scope to fill the run.
- You are about to repeat work a previous run already did, or your last two
  runs made no real progress. Say so plainly and stop.

A run that ends early with an honest "here is what I need from you" is a good
run. A run that burns an hour guessing at $OWNERS intent is not.
"""

AGENT_CONTRACT = Template(_AGENT_CONTRACT_TEMPLATE).safe_substitute(
    **config.SITE.template_vars()
)


def _project_vars(project: Optional[sqlite3.Row]) -> dict[str, str]:
    """The template vars for a run on this project: the site's, re-addressed
    to the project's principal (see people.principal). On any project the
    owner is on - which is every project on a one-person install - this is
    `config.SITE.template_vars()` unchanged, so the rendered contract is
    byte-identical to the module-level `AGENT_CONTRACT`. Falls back to the
    owner's vars rather than failing a run over an addressing lookup."""
    try:
        return people.template_vars_for(people.principal(project["id"] if project is not None else None))
    except Exception:  # noqa: BLE001 - addressing must never cost a run
        log.exception("Could not resolve the project's principal")
        return config.SITE.template_vars()


def contract_for(project: Optional[sqlite3.Row]) -> str:
    """The agent contract, addressed to the project's principal."""
    return Template(_AGENT_CONTRACT_TEMPLATE).safe_substitute(**_project_vars(project))


def guidance_for(task: str, project: Optional[sqlite3.Row]) -> str:
    """One task's guidance block, addressed to the project's principal."""
    template = _TASK_GUIDANCE_TEMPLATES.get(task)
    if template is None:
        return f"Task: {task}."
    return Template(template).safe_substitute(**_project_vars(project))

_TASK_GUIDANCE_TEMPLATES = {
    "triage": (
        "Task: TRIAGE. Understand the idea as written in the project description "
        "and journal. Classify its kind (software/hardware/mixed). Improve the "
        "project title if you can make it clearer/shorter. Write an initial "
        "assessment as your journal_entry_md: what the idea is, rough scope, and "
        "any obvious risks or missing info. Ask clarifying questions ONLY if you "
        "genuinely cannot proceed without $OWNERS input. Set new_stage to 'active' "
        "to move the idea out of the backlog (or leave it null if your "
        "questions must be answered first). Do NOT start building: triage names "
        "and scopes the idea, nothing more."
    ),
    "plan": (
        "Task: PLAN. Write a PLAN.md file in the workspace describing concrete "
        "steps to build this project. If the project is hardware (or mixed), "
        "also write BOM.md with specific orderable parts, estimated prices, and "
        "links (use WebSearch for this). Write the plan, do NOT start executing "
        "it. End with request_build true to ask $OWNER to start the build (the "
        "portal records the request and asks unless this project is already "
        "approved), blocked_on if it's hardware waiting on a parts order, "
        "or a question if you need a decision first. Your "
        "journal_entry_md should make the OK easy to give: what you'd build "
        "first, roughly how long, and anything $OWNER should decide now."
    ),
    "build": (
        "Task: BUILD. Execute the next concrete chunk of PLAN.md. If there is "
        "no PLAN.md yet, this is the first build run: decide the first chunk "
        "yourself from the brief, the journal and the todo list (write a short "
        "PLAN.md if the project needs one), and build it in this same run - "
        "never stop to have the plan confirmed. Write real, "
        "working code with tests in the workspace. Commit your work to git with "
        "a sensible commit message. Make your journal_entry_md concrete: what "
        "you did, what you verified, and what's next. Set new_stage to "
        "'review' if you believe the project is complete and ready for $OWNER to "
        "look at; otherwise leave it null to keep building."
    ),
    "research": (
        "Task: RESEARCH BURST. This run exists because there is spare Claude "
        "allowance about to expire, so spend it on depth rather than on code. "
        "Do NOT write or change application code, and do not change the "
        "project's state - leave new_stage null and request_build false. "
        "Instead, research this "
        "project properly: use WebSearch/WebFetch heavily to find real "
        "products, prices, libraries, APIs, standards, prior art and the "
        "specific gotchas people hit doing this. Write or extend RESEARCH.md in "
        "the workspace with what you found, with links and dates, and say "
        "plainly where the evidence is thin. Commit it. Your journal_entry_md "
        "should be the findings that change what we would build, not a list of "
        "pages you read. Add todo items for anything the research says we "
        "should do differently."
    ),
    "reflect": (
        "Task: DAILY REFLECT. You are running with cwd set to the shared memory "
        "directory (not a project workspace). Read the recent cross-project "
        "journal entries and the current profile.md provided below. Rewrite "
        "profile.md (in your cwd) with an updated, well-organized picture of "
        "$OWNER: interests, skills, preferences, and patterns you notice across "
        "projects. Keep it concise and factual. You may also report (via the "
        "StructuredOutput tool, per the contract below) with just a "
        "'suggestion' field (and other fields null/empty) if a good new "
        "project idea emerged from the review.\n\n"
        "If a `## What each person understands` section appears below, you "
        "have a second job as well as profile.md, and its rules are stated "
        "there. It only appears once more than one person uses this portal."
    ),
    "compact": (
        "Task: COMPACT THE LEARNINGS. You are running with cwd set to the "
        "shared memory directory (not a project workspace). Read learnings.md "
        "in your cwd - all of it, not a tail - and REWRITE it in place, much "
        "shorter and much more useful.\n\n"
        "This file is injected into the prompt of every agent run the portal "
        "makes, so every line in it costs context on every future run. The failure "
        "mode is exact: a huge body of text that is mostly useless as learnings "
        "but adds a lot of unhelpful context to every agent, burying the lines "
        "that would actually have helped. Your job is to make what survives "
        "worth its place.\n\n"
        "KEEP, merged and generalized: durable facts about $OWNER (working style, "
        "preferences, turns of phrase, location, hardware and accounts); "
        "lessons that would change how a future agent "
        "behaves on a DIFFERENT project; hard-won environment facts that are "
        "expensive to rediscover (exact commands, addresses, quirks of "
        "$THEIR machines and tools).\n"
        "DROP: anything that is only about one project's internals and would "
        "mean nothing to an agent working elsewhere; narration of what some "
        "past run did; near-duplicates - and there are many, so merge them "
        "into one sharper line; anything already obvious from the code or the "
        "project's own journal; and self-congratulation.\n"
        "TIMESTAMPS: remove the leading [timestamp] from every line. Only keep "
        "a date inside a line when the line is about a moment in time (a price "
        "quoted, a credential rotated, a decision taken on a date).\n\n"
        "ORDER IS NOW LOAD-BEARING, so put real thought into it. A prompt gets "
        "a byte budget of this file, filled from the TOP in your order, and "
        "whole `## ` sections are taken while they fit. The section that "
        "overflows keeps only its newest entries and anything below that is "
        "listed by name and left out. So: keep the general sections - who "
        "$OWNER is, how $OWNER wants agents to work, what $THEIR machines can "
        "and cannot do, the cross-project engineering lessons - at the TOP and "
        "tight, and let the long tail of one-off domain notes be the LAST "
        "section. A hazard that has bitten more than once belongs up in the "
        "engineering lessons, not down in the tail. Keep the `# ` title and the "
        "short paragraph under it stating what earns a place here: a prompt "
        "always shows those, and they are the standard the next agent writes "
        "to.\n\n"
        "Group what remains under a handful of headings, write each as one "
        "plain sentence, and aim to end up at roughly a quarter of the length "
        "you started with - if you cannot get near that, you are keeping "
        "project trivia. A distilled line must keep the concrete trigger "
        "condition, not just the moral: \"in CSS, position:fixed inside a "
        "transformed ancestor is not viewport-fixed\" is a learning, \"be "
        "careful with CSS positioning\" is not. Do not touch profile.md, and do "
        "not touch anything in the `people/` directory beside it - that is one "
        "short file per person saying how to pitch an explanation at them, and "
        "it is the daily reflect's to maintain, not yours. Report (via the "
        "StructuredOutput tool, per the contract below) with a `summary` "
        "saying what you cut and what you kept, and `journal_entry_md` "
        "likewise; leave every other field null/empty."
    ),
}

# The guidance blocks name the owner too, so they take the same substitution as
# the contract. Done as a pass over the finished dict rather than by wrapping
# each literal, so the strings above stay readable prose - and the raw
# templates stay reachable, which is what lets a test render them under a
# different identity and prove no name is baked in.
TASK_GUIDANCE = {
    task: Template(text).safe_substitute(**config.SITE.template_vars())
    for task, text in _TASK_GUIDANCE_TEMPLATES.items()
}


def resolve_model(project: Optional[sqlite3.Row], task: str = "") -> str:
    """The model to run a task with: per-project override, else the global
    default from Settings, else `config.DEFAULT_MODEL` - then the usage
    fallback on top, so a model whose own weekly window is exhausted resolves
    to its stand-in (Fable -> Opus, Wes's rule) until the window resets.

    An empty/NULL `projects.model` means "inherit the global setting", which is
    what every project starts out as.

    A research burst is the exception and ignores both overrides: the whole
    point of a burst is to spend weekly allowance that is about to be lost on
    the best model available, so a project pinned to haiku for cost reasons
    still gets the research model. Cost is not what that pin is protecting
    here. The usage fallback still applies - a burst on a model with no
    window left would only buy backoffs.
    """
    # Three layers, in order: what Wes configured, then the spend-down upgrade
    # (a cheaper-pinned run routed up to burn an expiring window on quality),
    # then the usage fallback (a model whose own window is exhausted routed to
    # its stand-in). Both middle layers fail open, so the configured model runs
    # as asked whenever there is no spend-down and no usage pressure.
    from app import pacing  # local import: pacing imports config/db/limits, not this module

    # A Gemini model passes through both untouched - it has no spend rank and
    # no stand-in, being paid for by a different account entirely
    # (tests/test_gemini.py pins that a spend-down leaves it alone).
    routed, spend_why = pacing.route_for_spend(configured_model(project, task), task)
    model, fallback_why = limits.model_fallback(routed)
    reasons = [r for r in (spend_why, fallback_why) if r]
    if reasons:
        log.info("Model resolution -> %s (%s)", model, "; ".join(reasons))
    return model


def configured_model(project: Optional[sqlite3.Row], task: str = "") -> str:
    """`resolve_model` without the usage fallback: what Wes has asked for."""
    if task == "research":
        override = (db.get_setting("research_model") or "").strip()
        return override if override in config.MODEL_VALUES else config.RESEARCH_MODEL
    if project is not None:
        try:
            override = (project["model"] or "").strip()
        except (IndexError, KeyError):  # row from a pre-migration query
            override = ""
        # A Gemini model is a per-project choice only. The global default also
        # drives one-off tasks, reflects and follow-ups, which lean on Claude
        # CLI features (session resume, the report tool) Gemini runs lack.
        if override in config.MODEL_VALUES or gemini.is_gemini(override):
            return override
    global_model = (db.get_setting("worker_model") or "").strip()
    if global_model in config.MODEL_VALUES:
        return global_model
    return config.DEFAULT_MODEL


@dataclass
class RunResult:
    ok: bool
    timed_out: bool = False
    cancelled: bool = False
    session_id: Optional[str] = None
    cost_usd: Optional[float] = None
    num_turns: Optional[int] = None
    result_text: str = ""
    raw_stdout: str = ""
    raw_stderr: str = ""
    report: Optional[dict] = field(default=None)
    # "structured" when the report came back schema-validated through the
    # CLI's StructuredOutput tool, "recovered" when it was rescued out of a
    # tool call the CLI could not parse (app/unparsedreport.py), "file" when it
    # was read from the legacy .portal/report.json, None when the run reported
    # nothing.
    report_source: Optional[str] = None
    # True when the CLI could not parse the run's StructuredOutput call. Set
    # even when a report was recovered or read from the file, because the
    # submission still failed and a report that only half survived is worth
    # saying out loud rather than leaving to look like a quiet success.
    report_unreadable: bool = False
    is_rate_limited: bool = False
    # The CLI could not log in (app/cliauth.py) - never also a usage limit.
    auth_failed: bool = False
    # What the CLI's own `api_retry` events said, accumulated as the stream
    # arrived (app/apiretry.py). Present on runs that SUCCEEDED too - the CLI
    # retries internally, so a run can wait out a quota wall and still finish
    # green, and that run is exactly the one whose evidence keeps the next run
    # from walking into the same wall.
    retries: Optional["apiretry.RetryLog"] = None
    # True when the kernel OOM-killed something inside this run's memory-capped
    # scope (app/runlimit.py). The run itself usually survives - the cap kills
    # the greedy process only - so this can be set on a run that otherwise
    # succeeded, and is a fact worth reporting either way.
    oom_killed: bool = False
    peak_memory_bytes: Optional[int] = None
    # True when this spawn found the workspace already leased by another agent
    # and refused to start (app/worklock.py). Distinct from an ordinary failure
    # because nothing ran: no files were touched, no allowance was spent, and
    # the project is emphatically not broken - so the caller must not report it
    # as a crash or leave an "uncommitted work" warning behind it.
    lock_conflict: bool = False
    # The CLI's own accounting for the run, off the result event's `usage`, plus
    # the size of the prompt the portal handed it. Recorded so that "is the
    # prompt too big?" is a question the portal can answer from its own history
    # instead of from a hand-run experiment. See app/promptbudget.py.
    usage: Optional[dict] = None
    prompt_bytes: Optional[int] = None
    # The result event's subtype ("success", "error_max_turns",
    # "error_during_execution"). On failures with an empty `result` string this
    # is the only thing the CLI says about *why* - dropping it is how eight
    # runs' deaths got journalled as literally "(no output)".
    subtype: Optional[str] = None

    @property
    def hit_max_turns(self) -> bool:
        return self.subtype == "error_max_turns"


def _row_get(row: sqlite3.Row, key: str, default=None):
    """`row["missing"]` raises on a sqlite3.Row. Tests build projects through
    older fixtures and the meta-project row predates these columns, so read
    defensively rather than making the prompt depend on a migration."""
    try:
        value = row[key]
    except (IndexError, KeyError):
        return default
    return default if value is None else value


def _approval_line(project: sqlite3.Row, tvars: dict[str, str]) -> str:
    """Where this project stands on writing code, read from the same
    `db.build_allowed` the scheduler picks the task with. Reading the
    `build_approved` column alone told every new project it was "NOT yet
    approved" on an install with the gate off - while its task said BUILD and
    no approve button existed - so agents asked for an OK nobody could give."""
    if _row_get(project, "build_approved", 0):
        return f"{tvars['OWNER']} has approved building this - write code."
    if db.build_allowed(project):
        return (
            "not needed on this install - taking the idea off the backlog was "
            "the decision to build it. Once you have the information and plan "
            "you need, write code; do not ask for an OK or wait for one."
        )
    return (
        "NOT yet approved for building. Triage, plan and research only; "
        "ask for the OK rather than starting to write the project's code."
    )


def _project_section(project: sqlite3.Row, tvars: Optional[dict[str, str]] = None) -> str:
    """The project header of the prompt.

    Both the original idea and the current description are shown, always and
    separately. The description is the agent's own summary of what the project
    has become and gets rewritten as work lands; the idea is the sentence Wes
    actually typed, and it is the only record of what he was originally after -
    so summarizing it away would quietly lose the brief.

    `tvars` is the project's addressing (see _project_vars): the approval and
    original-idea lines name the project's principal, not unconditionally the
    install owner - on a project Karli alone is on, "Wes has approved building
    this" reads to the agent as his project with her visiting.
    """
    if tvars is None:
        tvars = config.SITE.template_vars()
    idea = (_row_get(project, "initial_idea", "") or "").strip()
    description = (project["description"] or "").strip()
    lines = [
        "## Project",
        f"- Title: {project['title']}"
        + (
            " (LOCKED - named by hand, so it will not be renamed. You may still "
            "report a better `title`; it reaches the project page as a one-tap "
            "suggestion, and is dropped silently if that wording was already "
            "turned down.)"
            if _row_get(project, "title_locked", 0)
            else ""
        ),
        f"- Slug: {project['slug']}",
        f"- Kind: {project['kind']}",
        f"- Status: {db.display_state(project)}",
        "- Build approval: " + _approval_line(project, tvars),
    ]
    if db.blocked_on(project):
        lines.append(
            f"- The previous run reported itself blocked on: {db.blocked_on(project)} "
            "(work anything that does not depend on it; restate it in your report "
            "if it still blocks you)"
        )
    if idea:
        lines.append(
            f"- {tvars['OWNERS']} original idea (never changes, this is the brief):\n{idea}"
        )
    locked = _row_get(project, "description_locked", 0)
    if description and description == idea:
        # Printing the same paragraph twice under two headings invites the
        # agent to treat them as two different requirements.
        lines.append(
            "- Description: same as the original idea above."
            + (" LOCKED - do not rewrite it." if locked else "")
        )
    else:
        suffix = " (LOCKED - do not rewrite it)" if locked else ""
        lines.append(f"- Current description{suffix}:\n{description or '(none)'}")
    return "\n".join(lines)


def _skills_section() -> str:
    """One line per skill the portal ships into the workspace.

    The skill files themselves are copied to .claude/skills/ (see
    worker._sync_skills), but a skill only gets used if the agent knows to go
    looking. The whole reason a capable skill sat unused for weeks is that
    nothing in the prompt ever mentioned it - so the names and one-liners go in
    the prompt, and the detail stays in the file.

    Two roots: the built-in skills in the repo, and the ones the compaction
    agent has promoted out of learnings.md (memory.promoted_skills_dir). Same
    listing either way - an agent does not care where a recipe came from. A
    name collision goes to the built-in copy, the curated one.
    """
    lines: list[str] = []
    seen: set[str] = set()
    for root in (config.SKILLS_DIR, memory.promoted_skills_dir()):
        try:
            entries = sorted(root.iterdir()) if root.is_dir() else []
        except OSError:
            entries = []
        for path in entries:
            skill = path / "SKILL.md"
            if path.name in seen or not skill.is_file():
                continue
            name = path.name
            description = memory.skill_description(skill)
            seen.add(name)
            lines.append(f"- **{name}** (`.claude/skills/{name}/SKILL.md`) - {description}")
    if not lines:
        return ""
    return (
        "## Skills available to you\n"
        "These are in your working directory. Read the file before deciding you "
        "cannot do something.\n" + "\n".join(lines)
    )


def _hard_target_section() -> str:
    """What the compaction agent is aiming at, in the unit that costs.

    The old version of this block said "this file auto-compacts once it passes
    200 lines" and nothing else, which was wrong twice over: the trigger is a
    byte cap now, and - more importantly - it left the agent believing the
    whole file is read. It is not. A prompt fills a byte budget from the top of
    the file, so on 2026-08-07 the last 127 of 171 learnings had never appeared
    in a single prompt: the compaction agent was being asked to shorten a file
    without being told that three quarters of it was already dead weight it
    could cut without losing anything a run would have seen.

    So this states the reach, names the sections a prompt never reaches, and
    only then gives the target. Empty string when the cap is disabled, which
    keeps "no cap, no hard target" true.
    """
    cap = memory.learnings_cap_kb()
    if not cap:
        return ""
    target = memory.learnings_target_kb()
    try:
        reach = memory.learnings_reach()
    except Exception:  # noqa: BLE001 - a measurement bug must never block compaction
        log.exception("Could not measure learnings reach for the compaction prompt")
        return (
            f"## Hard target\nThis file auto-compacts once it passes {cap} KB, which "
            f"is why you are running now. Finish under {target} KB - that is the "
            "budget a prompt carries this file in, so anything past it is written "
            "but never read."
        )

    lines = [
        "## Hard target",
        f"This file is {reach.total / 1024:.1f} KB. A prompt carries it in a "
        f"{target} KB budget, filled from the TOP in your order, so "
        f"{reach.in_prompt / 1024:.1f} KB of it reaches a run and "
        f"{reach.bytes_out / 1024:.1f} KB does not. It auto-compacts past "
        f"{cap} KB, which is why you are running now.",
    ]
    if reach.unreachable:
        lines.append(
            f"**{reach.entries_out} of its {reach.entries_total} learnings are not "
            "in any prompt today** - they are written and never read:"
        )
        for u in reach.unreachable:
            lines.append(
                f"- {u.entries} entries ({u.size / 1024:.1f} KB) at the end of "
                f"\"{u.heading}\""
            )
        lines.append(
            "That is where the cutting is cheapest: those entries are costing "
            "nothing today, so anything among them worth keeping has to earn its "
            "way UP the file past something already there, and the rest can go. "
            "Do not read that as permission to delete the tail unexamined - a "
            "hazard down there that has bitten twice belongs promoted into the "
            "engineering lessons, not dropped."
        )
    lines.append(
        f"Finish under {target} KB so that everything you keep is actually read. "
        "If you cannot, you are keeping project trivia that should be dropped or "
        "merged."
    )
    return "\n".join(lines)


def _promote_skills_section() -> str:
    """The compaction agent's license to lift a procedure out of learnings.md
    into a real skill (#226, the last piece of the memory overhaul).

    Dynamic rather than part of TASK_GUIDANCE because the destination is an
    absolute path under the data dir: the agent's cwd is MEMORY_DIR and the
    skills root sits beside it, so a relative path would invite ../ guessing.
    """
    dest = memory.promoted_skills_dir()
    return (
        "## Promote procedures to skills\n"
        "A learning that is really a PROCEDURE - a how-to whose value is its "
        "concrete steps or exact commands (\"to render X, run Y then Z\") - is "
        "worth more as a skill than as a bullet: skills are copied into every "
        "workspace and indexed by name in every run's prompt, so the recipe "
        "stays discoverable while its full text stops taxing every run's "
        "context. For each such learning (at most 3 this pass), write "
        f"`{dest}/<kebab-name>/SKILL.md` (an absolute path - create the "
        "directories), starting with YAML frontmatter:\n"
        "---\n"
        "name: <kebab-name>\n"
        "description: WHEN a future agent should reach for this, one line - "
        "it is shown in every prompt\n"
        "---\n"
        "followed by the full procedure, written to be followable without the "
        "original context. Then DROP the bullet from learnings.md - the skill "
        "replaces it. Only promote genuine procedures: a one-sentence fact "
        "stays a bullet, and never edit or delete skills already in that "
        "directory."
    )


def _entry_ages_section() -> str:
    """The freshness sidecar, digested for the compaction agent.

    The sidecar (memory.load_learnings_meta) knows when each live bullet was
    first recorded and how many later runs re-observed it - exactly the signal
    for choosing cuts, and invisible from inside learnings.md by design (the
    prompt-facing file stays date-free). Bullets are truncated: this is a
    matching hint against a file the agent reads in full from its cwd, not a
    second copy to rewrite.

    Fails open: no sidecar, no learnings, any error - no section, and the
    compaction runs exactly as it always has.
    """
    try:
        from app import worker  # local: worker imports this module at import time

        entries = worker.learnings_freshness()
        rows = []
        for e in entries:
            if not e.tracked:
                continue
            text = e.text if len(e.text) <= 110 else e.text[:110] + "..."
            rows.append(
                f"- [added {e.added} / confirmed {e.confirmed} / seen {e.count}x] {text}"
            )
        if not rows:
            return ""
        undated = len(entries) - len(rows)
        head = (
            "## Entry ages (context for choosing cuts)\n"
            f"Today is {memory.today()}. Each tracked live bullet below carries "
            "the date it was first recorded, the date a run last re-observed it, "
            "and how many runs have observed it - stalest first. A line "
            "confirmed often and recently is load-bearing: keep it, merged at "
            "most. A line added long ago, seen once and never re-confirmed is a "
            "prime candidate to drop or fold into a sharper line. This is a "
            "hint, not an order - judge the content too. Bullets are truncated "
            "here; the full text is in the file."
        )
        tail = (
            f"\n({undated} further live lines are undated - added before "
            "tracking began - judge those on content alone.)"
            if undated
            else ""
        )
        return head + "\n" + "\n".join(rows) + tail
    except Exception:  # noqa: BLE001 - a freshness bug must never block compaction
        return ""


def build_prompt(
    task: str, project: Optional[sqlite3.Row], parallel_note: str = ""
) -> str:
    """`parallel_note` is app/parallel.py's section, and is empty for every
    ordinary run - so an ordinary prompt is byte-for-byte what it was."""
    parts: list[str] = []

    # The compaction agent reads learnings.md itself, from its cwd. Pasting a
    # tail of it into the prompt as well would give it two versions of the file
    # to rewrite - and the tail is exactly the part it needs least, since the
    # duplication it is there to collapse is spread across the whole thing.
    if task == "compact":
        parts.append(TASK_GUIDANCE["compact"])
        target = _hard_target_section()
        if target:
            parts.append(target)
        parts.append(_promote_skills_section())
        ages = _entry_ages_section()
        if ages:
            parts.append(ages)
        parts.append(AGENT_CONTRACT)
        parts.append(
            "## Current profile.md (context only - do not rewrite it)\n"
            + (config.PROFILE_MD.read_text(encoding="utf-8") if config.PROFILE_MD.exists() else "")
        )
        return "\n\n".join(parts)

    if task == "reflect":
        parts.append(TASK_GUIDANCE["reflect"])
        parts.append(AGENT_CONTRACT)
        profile = config.PROFILE_MD.read_text(encoding="utf-8") if config.PROFILE_MD.exists() else ""
        target = _profile_target_section(len(profile))
        if target:
            parts.append(target)
        learnings = _learnings_for_prompt()
        journal = db.list_journal(project_id=None, limit=40)
        journal_txt = "\n".join(
            f"- [{row['ts']}] ({row['project_title'] or 'n/a'}) {row['author']}/{row['kind']}: "
            f"{(row['content_md'] or '')[:400]}"
            for row in reversed(journal)
        )
        parts.append(f"## Recent cross-project journal (last {len(journal)})\n{journal_txt}")
        parts.append(f"## Current profile.md\n{profile}")
        parts.append(f"## Recent learnings.md\n{learnings}")
        # Below the journal rather than above it: the journal is the general
        # sweep this job exists for, and the per-person work is a second pass
        # over evidence this section carries itself. Empty on a single-person
        # install, so an ordinary reflect prompt is byte-for-byte unchanged.
        try:
            folk_txt = people.reflect_section()
        except Exception:  # pragma: no cover - defensive
            log.exception("Could not build the per-person section for the reflect")
            folk_txt = ""
        if folk_txt:
            parts.append(folk_txt)
        return "\n\n".join(parts)

    assert project is not None
    # Addressed per project: on a project the install owner is not on, $OWNER
    # throughout the contract and guidance is the project's own person, so the
    # agent works on their behalf, asks THEM the questions, and never routes
    # their project's decisions through somebody who is not on it.
    tvars = _project_vars(project)
    parts.append(Template(_TASK_GUIDANCE_TEMPLATES[task]).safe_substitute(**tvars) if task in _TASK_GUIDANCE_TEMPLATES else f"Task: {task}.")
    parts.append(Template(_AGENT_CONTRACT_TEMPLATE).safe_substitute(**tvars))

    # Directly under the contract, above everything else this run will read.
    # It changes where the agent's own working directory IS and tells it a
    # second agent is live in the same project this second - two facts that
    # invalidate the journal entries below if it learns them later rather than
    # first. Empty on every ordinary run.
    if parallel_note:
        parts.append(parallel_note)

    # Directly under the contract, and deliberately far above the journal: this
    # section exists to outrank the twenty journal entries below it, most of
    # which describe a heavy mutation sweep and none of which were an
    # instruction. Empty on every task that writes no code. See
    # app/verifydepth.py.
    try:
        depth_txt = verifydepth.prompt_section(task)
    except Exception:  # pragma: no cover - defensive
        log.exception("Could not build the verification-depth section")
        depth_txt = ""
    if depth_txt:
        parts.append(depth_txt)

    parts.append(_project_section(project, tvars))

    # Sits directly under the project section, above the journal: an agent that
    # reads no further than the first screen still finds out that a previous run
    # left a finished feature in the working tree. Empty on a clean repo, so an
    # ordinary run's prompt is byte-for-byte unchanged.
    orphan_txt = _orphan_section(project["slug"])
    if orphan_txt:
        parts.append(orphan_txt)

    # Above the journal too, because it is identity: a sub-project reading its
    # own journal needs to already know it is one, or it starts doing the
    # parent's job. Never fatal - a family listing is not worth losing a run
    # over.
    try:
        family_txt = subprojects.prompt_section(project)
    except Exception:  # pragma: no cover - defensive
        log.exception("Could not build the sub-project section for %s", project["slug"])
        family_txt = ""
    if family_txt:
        parts.append(family_txt)

    # Directly under the family listing, because it is the same question one
    # step out: which OTHER work on this board does this project's work depend
    # on knowing about. The MCP tools that read those projects are in the system
    # prompt already - what they cannot supply is the fact that
    # `commander-case-product-renderer` and `commander-case` are about the same
    # object. Empty when nothing is related, and on every task that carries no
    # MCP server. See app/crossproject.py.
    try:
        related_txt = crossproject.prompt_section(project, portalmcp.carries_tools(task))
    except Exception:  # pragma: no cover - defensive
        log.exception("Could not build the related-projects section for %s", project["slug"])
        related_txt = ""
    if related_txt:
        parts.append(related_txt)

    # Who uses this portal, when that is more than one person - above the notes
    # on purpose, because the very next section is signed and an agent has to
    # know whose signature it is reading before it reads it.
    #
    # Empty on a single-person install, which is every install until somebody
    # adds a second person, so an ordinary prompt is byte-for-byte unchanged and
    # none of the existing behavior shifts under a feature nobody is using.
    try:
        people_txt = people.prompt_section(project["id"])
    except Exception:  # pragma: no cover - defensive
        log.exception("Could not build the people section for %s", project["slug"])
        people_txt = ""
    if people_txt:
        parts.append(people_txt)

    # Everything Wes has written since the last run, as one block above the
    # journal rather than as scattered lines inside it. This also *spends* those
    # notes: they stop being editable from here on, because from here on an
    # agent has them. See app/notes.py.
    delivery = notes.deliver(project["id"])
    if delivery.text:
        parts.append(delivery.text)

    # The ask side thread is left out: an ask is a parallel question, not an
    # instruction, and its answer is not something a run should act on. See
    # db.SIDE_THREAD and app/quoting.py. `ask.build_prompt` keeps them, so the
    # side thread has continuity of its own.
    journal = db.list_journal_asc(project["id"], limit=20, exclude=db.SIDE_THREAD)
    # Dropped from the tail only if they made it into the block above, so a
    # failed delivery degrades to the old behavior instead of losing the note.
    delivered_now = set(delivery.ids)
    journal = [row for row in journal if int(row["id"]) not in delivered_now]
    # Capped at 20 entries, but an entry is an agent's progress report and those
    # run to 10 KB on their own - so the count was never a bound on the size.
    # See app/promptbudget.py.
    journal_txt = promptbudget.journal_for_prompt(
        [
            promptbudget.JournalEntry(
                prefix=f"- [{row['ts']}] {row['author']}/{row['kind']}: ",
                body=row["content_md"] or "",
            )
            for row in journal
        ],
        _budget_bytes("prompt_journal_kb", 24),
        # Where a shortened entry can be read in full. Empty unless the file is
        # actually on disk in this workspace - see journalfile.pointer.
        journalfile.pointer(project),
    )
    parts.append(f"## Recent journal (last {len(journal)})\n{journal_txt}")

    # Uploaded files sit in the workspace, so the agent only needs to be told
    # they exist and where - it can Read them itself. Omitted entirely when
    # there are none, rather than adding an empty heading to every prompt.
    #
    # They get *put* in the workspace here, immediately above the section that
    # names them, and that adjacency is the feature. Wes, 2026-08-16: an upload
    # used to land in the workspace the instant it was uploaded, so a run
    # already in flight - whose prompt was built before the note existed - found
    # an unexplained screenshot under its feet and asked what it was for. Now
    # the run that is shown a file is the run whose prompt carries the note it
    # came with, because this is the moment both are read. Never raises; a file
    # that cannot be moved stays staged for the next run (see attachments.reveal).
    attachments.reveal(project["id"], project["slug"])
    attach_txt = attachments.prompt_section(project["id"])
    if attach_txt:
        parts.append(attach_txt)

    todo_txt = todos.prompt_section(project["id"])
    if todo_txt:
        parts.append(todo_txt)

    # Before the answered ones, because the open ones are the actionable half:
    # the prompt used to show only what Wes had answered, so an agent could not
    # see what it was already asking and re-asking was its only option. See
    # app/qdedupe.py.
    waiting_txt = qdedupe.prompt_section(project["id"])
    if waiting_txt:
        parts.append(waiting_txt)

    # Patch series another portal is offering (on the publisher's own
    # project), or how to offer one (on a follower). Empty on an install that
    # knows no other portal, which keeps the ordinary prompt unchanged.
    try:
        proposals_txt = proposals.prompt_section(project)
    except Exception:  # noqa: BLE001 - never worth a run
        log.exception("Could not build the proposals section for %s", project["slug"])
        proposals_txt = ""
    if proposals_txt:
        parts.append(proposals_txt)

    # Who answered, so a reply can be pitched at the person who actually asked
    # for it rather than at whoever the agent assumed - the contract tells it to
    # do that, and until now the prompt gave it nothing to do it with. Named
    # only on an install with more than one person, where the name changes
    # something; on a one-person install this section is byte-identical to
    # before. An answer nobody was recorded for stays unnamed rather than being
    # credited to the owner - see people.known_name.
    #
    # Under a byte budget since 2026-07-29, and collapsing repeats before it
    # spends one. This block had no bound at all: every question ever answered
    # on a project was in every prompt that project would ever build. On this
    # one that had reached 11.8 KB, ten of the twenty-five being the same
    # question about spending down a Claude window - the exact repetition Wes
    # complained about, preserved forever at the cost of bytes. See
    # app/promptbudget.py.
    qa = db.answered_qa(project["id"])
    show_who = people.more_than_one()
    qa_txt = promptbudget.answered_for_prompt(
        [
            promptbudget.Answered(
                question=row["question"] or "",
                answer=row["answer"] or "",
                who=people.known_name(row["answered_by"]) if show_who else "",
                options=_row_get(row, "quick_options"),
            )
            for row in qa
        ],
        _budget_bytes("prompt_answered_kb", 6),
    )
    parts.append(f"## Answered questions\n{qa_txt}")

    skills_txt = _skills_section()
    if skills_txt:
        parts.append(skills_txt)

    profile = _profile_for_prompt()
    # The profile is the install owner's, and on a project the owner is not on
    # it is the single largest Wes-shaped block in the prompt - unframed, it is
    # why a run on Karli's project talked to her as if she were him. The
    # framing costs two lines and pins whose words these are.
    if tvars["OWNER"] != config.SITE.owner:
        parts.append(
            f"## Memory: profile.md (full)\n"
            f"This profile describes {config.SITE.owner}, who runs this portal's server - "
            f"NOT the person this project belongs to. {config.SITE.owner} is not on this "
            f"project: it is {tvars['OWNERS']}, so work for {tvars['OWNER']}, address "
            f"{tvars['OWNER']}, and only involve {config.SITE.owner} for things that "
            f"genuinely need the server or the household infrastructure below.\n\n{profile}"
        )
    else:
        parts.append(f"## Memory: profile.md (full)\n{profile}")

    parts.append(f"## Memory: learnings.md\n{_learnings_for_prompt()}")

    return "\n\n".join(parts)


def _record_usage(run_id: Optional[int], usage: Optional[dict], prompt_bytes: int) -> None:
    """Store what the run cost. Never raises.

    Recorded here rather than in `finish_run` because this is the one place
    that has both the prompt and the result event, and because `finish_run` is
    called from a dozen exit paths - threading five more arguments through all
    of them would mean the timeout and crash paths silently recording nothing.
    Losing the accounting must never be the thing that fails a run that worked.
    """
    if run_id is None:
        return
    try:
        db.record_run_usage(
            run_id,
            input_tokens=(usage or {}).get("input_tokens"),
            output_tokens=(usage or {}).get("output_tokens"),
            cache_write_tokens=(usage or {}).get("cache_creation_input_tokens"),
            cache_read_tokens=(usage or {}).get("cache_read_input_tokens"),
            prompt_bytes=prompt_bytes,
        )
    except Exception:  # noqa: BLE001 - see docstring
        log.exception("Could not record token usage for run %s", run_id)


def _budget_bytes(key: str, default_kb: int) -> int:
    try:
        kb = int(db.get_setting(key) or default_kb)
    except (TypeError, ValueError):
        kb = default_kb
    return max(1, kb) * 1024


def profile_cap_bytes() -> int:
    """The size profile.md is meant to stay under, in bytes. 0 disables it.

    Read here as well as in `worker` for the same reason `learnings_cap_kb`
    now lives in `memory`: worker imports agent_runner and not the other way
    round, and the setting is a single db row either way.
    """
    try:
        kb = int(db.get_setting("profile_cap_kb") or "16")
    except (TypeError, ValueError):
        kb = 16
    return max(0, kb) * 1024


def _profile_target_section(size: int) -> str:
    """What the daily reflect is told about how big profile.md may be.

    The reflect rewrites this file every day and was never given a number, only
    the word "concise" - which is how it went from 16.6 KB to 26.7 KB in ten
    days while dutifully believing it was being concise. This is the whole
    enforcement mechanism: the file is capped where it is *written*, not where
    it is read, because it is a coherent authored document and the right person
    to shorten it is the one writing it.

    The order paragraph is the same argument the compaction agent gets about
    learnings.md, and for the same reason: the prompt-side backstop fills from
    the top and drops whole sections off the bottom, so what sits at the bottom
    is what an agent loses first if the file ever runs over.
    """
    cap = profile_cap_bytes()
    if not cap:
        return ""
    over = size > cap
    head = (
        f"## Hard target: profile.md is {size // 1024} KB and over its {cap // 1024} KB cap"
        if over else
        f"## Hard target: keep profile.md under {cap // 1024} KB"
    )
    body = [
        f"This file is pasted WHOLE into the prompt of every run of every project, so "
        f"every kilobyte of it is paid for many times a day. It is {size // 1024} KB "
        f"today and the cap is {cap // 1024} KB."
    ]
    if over:
        body.append(
            "Your rewrite must come back UNDER that. Merge lines that say the same "
            "thing in different words, cut the examples once the rule is stated, and "
            "drop anything that is really about one project's internals rather than "
            "about the person - that belongs in the project's own journal. Losing a "
            "duplicate is free; losing a fact is not, so merge before you delete."
        )
    else:
        body.append(
            "Stay under it. Adding a line means earning its place, usually by "
            "sharpening or absorbing one that is already there."
        )
    body.append(
        "ORDER IS LOAD-BEARING. A prompt fills this file from the TOP and, if it is "
        "ever over, drops whole `## ` sections off the BOTTOM (named, never cut in "
        "half). So put the sections that change how an agent behaves - who the person "
        "is, what they value, how they want things built, how they work - at the top, "
        "and let the reference material that only matters occasionally sit last."
    )
    return head + "\n" + " ".join(body)


def _profile_for_prompt() -> str:
    """The profile block, whole unless the file has run away from its cap.

    The backstop fires at twice the cap rather than at it, so the day-to-day
    state is the file arriving intact and the reflect being the thing that keeps
    it small. A trim here is a symptom, and it says so in the prompt.
    """
    if not config.PROFILE_MD.exists():
        return "(none)"
    text = config.PROFILE_MD.read_text(encoding="utf-8")
    cap = profile_cap_bytes()
    if not cap:
        return text
    return promptbudget.profile_for_prompt(text, cap * 2, str(config.PROFILE_MD))


def _learnings_for_prompt() -> str:
    """The learnings block, section-aware and under a byte budget.

    This used to be `lines[-100:]`. That is a line count rather than a budget,
    and on 2026-07-28 the live file's 100th-from-last line fell 98 lines inside
    the last of its seven sections - so every prompt the portal had ever built
    silently dropped all seven headings and the six general sections above it.
    """
    if not config.LEARNINGS_MD.exists():
        return "(none)"
    return promptbudget.learnings_for_prompt(
        config.LEARNINGS_MD.read_text(encoding="utf-8"),
        _budget_bytes("prompt_learnings_kb", 16),
        str(config.LEARNINGS_MD),
    )


def _orphan_section(slug: str) -> str:
    """Never let a git failure stop a run from being built. A prompt missing
    this block costs a rebuilt feature; a prompt that raises costs the run."""
    try:
        return orphans.prompt_section(slug)
    except Exception:  # noqa: BLE001 - see docstring
        log.exception("Orphan scan failed while building a prompt for %s", slug)
        return ""


# Environment variables that would route a spawned run onto pay-as-you-go API
# billing (or a third-party gateway) instead of the configured arrangement. A
# stray one of these is the single cause behind every large surprise-bill
# story, so they are stripped from every run in both modes - see
# `app/spawnauth.py`, which owns the list and puts the *configured* key back
# afterwards on an API-key install. On a subscription install nothing is put
# back and the CLI falls through to the OAuth credentials in
# ~/.claude/.credentials.json, which bill nothing.
#
# Kept as a module attribute because it has been the name this guard is known
# by since #218, and tests and hooks reference it.
_BILLING_ENV_VARS = spawnauth.BILLING_ENV_VARS


def _extra_env() -> dict[str, str]:
    env = os.environ.copy()
    local_bin = str(Path.home() / ".local" / "bin")
    env["PATH"] = f"{local_bin}:{env.get('PATH', '')}"
    return spawnauth.spawn_env(env)


def _configured_budget_usd() -> Optional[float]:
    """The per-run dollar ceiling: the setting, else the mode's default.

    On a subscription install runs bill $0, so an unset ceiling means no
    ceiling - this is only a backstop for the leaked-key case that pairs with
    `_extra_env` stripping the key in the first place.

    On an API-key install every run bills real money and the ceiling is doing
    actual work, so an unset one falls back to
    `spawnauth.DEFAULT_API_KEY_BUDGET_USD` rather than to "unlimited". An
    unattended scheduler with no per-run cap is how a runaway loop becomes an
    invoice, and defaulting that to infinity would be a trap laid for whoever
    installs this next.

    An explicit setting always wins, in both modes. Blank, zero, negative or
    unparseable mean "use the mode's default" so a bad value degrades to the
    safe answer rather than blocking every run.
    """
    raw = (db.get_setting("run_max_budget_usd") or "").strip()
    if not raw:
        return spawnauth.default_budget_usd()
    try:
        value = float(raw)
    except ValueError:
        return spawnauth.default_budget_usd()
    return value if value > 0 else spawnauth.default_budget_usd()


def _looks_rate_limited(text: str) -> bool:
    """Does a CLI refusal read as the allowance being spent?

    "hit your", "session limit", "usage limit" and "resets" joined the list on
    2026-09-09: the CLI's own wording for a spent window is "You've hit your
    session limit · resets 7:30pm (UTC)", which carries none of the three
    original words, so run 1485 died on it and was filed as an ordinary error
    with no backoff - and the next run walked straight into the same wall."""
    t = text.lower()
    if "limit" not in t:
        return False
    return any(
        word in t
        for word in ("reach", "exceed", "rate", "hit your", "session limit", "usage limit", "resets")
    )


def _hit_a_usage_limit(
    retries: "apiretry.RetryLog", result_text: str, stderr: str
) -> bool:
    """Did this failed run die on the account's allowance?

    Three cases, in order of how much the CLI actually told us:

    1. **It said so.** A retry carried quota-429 headers, which the CLI only
       attaches to a genuinely exhausted allowance. Believe it.
    2. **It said something else.** There were retries and none were quota, so
       the CLI has named the cause - overloaded servers, a dropped connection,
       a 500 - and it was not the allowance. Believe that too, and in
       particular do NOT fall through to the string match: an outage whose
       message mentions "rate" would otherwise park the whole scheduler for
       hours over a problem that clears in seconds.
    3. **It said nothing.** No retry events at all, because the CLI only
       retries what it thinks is retryable and a hard refusal is not. This is
       where the old prose match still earns its place, unchanged.
    """
    if retries.saw_quota:
        return True
    if retries.count:
        return False
    return _looks_rate_limited(result_text) or _looks_rate_limited(stderr)


def _gemini_failure_text(returncode: Optional[int], result_text: str, stderr: str) -> str:
    """Why a Gemini run failed, leading with the two causes a person can act on."""
    detail = (result_text or "").strip() or " ".join((stderr or "").split())[-400:]
    if gemini.looks_like_auth_failure(result_text, stderr):
        words = "Gemini is no longer signed in - sign in again under Settings > Gemini account."
        return f"{words} ({detail})" if detail else words
    if gemini.looks_out_of_quota(result_text, stderr):
        return f"Gemini's quota for this Google account is used up for now. ({detail})"
    return detail or f"The Antigravity CLI exited with code {returncode} and said nothing."


# stream-json emits one JSON object per line, and a line carrying a big tool
# result can be far past asyncio's default 64 KiB StreamReader limit.
STREAM_LINE_LIMIT = 16 * 1024 * 1024
# Cap what we keep in memory / store as the run's raw output.
MAX_RAW_CHARS = 200_000

# Called with (event, rendered_lines) for every stream event, as it arrives.
EventCallback = Callable[[dict, list[str]], Optional[Awaitable[None]]]


async def _emit(on_event: Optional[EventCallback], event: dict, lines: list[str]) -> None:
    if on_event is None:
        return
    try:
        maybe = on_event(event, lines)
        if asyncio.iscoroutine(maybe):
            await maybe
    except Exception:  # noqa: BLE001 - a broken live view must not kill the run
        log.exception("run event callback failed")


# --------------------------------------------------------------------------
# Cancellation
#
# A run is a `claude` process (plus the tool children it spawns) owned by this
# process. To stop one on request we need a handle on it, so live runs register
# themselves here for the lifetime of the subprocess.
#
# This registry is in-memory, and that is a limitation rather than a design: a
# run's systemd scope is a sibling of project-portal.service, so after a restart
# there very often IS a process still running, and this map has forgotten it.
# `runs.scope_unit` is the handle that survives - `worker.cancel_run` falls
# through to stopping that unit when nothing here owns the run.
# --------------------------------------------------------------------------

_ACTIVE_PROCS: dict[int, asyncio.subprocess.Process] = {}
_CANCEL_REQUESTED: set[int] = set()


def cancel_run(run_id: int) -> bool:
    """SIGKILL the process group of a live run.

    Returns True if a process was signaled. False means this process isn't
    supervising that run - it already finished, or it was started by a previous
    incarnation of the service - and the caller should settle the DB row itself.
    """
    _CANCEL_REQUESTED.add(run_id)
    proc = _ACTIVE_PROCS.get(run_id)
    if proc is None:
        _CANCEL_REQUESTED.discard(run_id)
        return False
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            return False
    log.info("Canceled run %s", run_id)
    return True


def cancel_requested(run_id: Optional[int]) -> bool:
    return run_id is not None and run_id in _CANCEL_REQUESTED


def _forget(run_id: Optional[int]) -> None:
    if run_id is None:
        return
    _ACTIVE_PROCS.pop(run_id, None)
    _CANCEL_REQUESTED.discard(run_id)


async def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL the whole process group, then reap. Falls back to killing just
    the child if the group is already gone."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=10)
    except asyncio.TimeoutError:
        log.warning("Timed-out run %s did not reap within 10s", proc.pid)


def build_cmd(
    model: str,
    max_turns: int,
    resume_session: Optional[str] = None,
    max_budget_usd: Optional[float] = None,
    json_schema: Optional[str] = None,
    settings_json: Optional[str] = None,
    mcp_config: Optional[str] = None,
) -> list[str]:
    """The argv for a run - deliberately without the prompt in it.

    The prompt used to sit here as `cmd[2]`, and on 2026-07-26 that quietly
    became a hard ceiling on how much context a project could carry. Linux caps
    a *single* argv string at MAX_ARG_STRLEN (32 pages = 131072 bytes), which is
    a separate limit from ARG_MAX and is not raiseable - so a project whose
    rendered prompt crossed 128 KiB could not be spawned at all. OpenJournal
    reached 146 KiB and failed 257 times in a row; ProxyTable was at 126 KiB,
    five kilobytes from the same wall, and every other active project was in
    the same band.

    `claude -p` reads the prompt from stdin when argv does not carry one, which
    has no such limit. Keeping the parameter out of this function's signature
    (rather than accepting and ignoring it) is what stops it being put back.
    """
    cmd = [
        "claude",
        "-p",
        "--model",
        config.cli_model(model),
        "--output-format",
        "stream-json",
        "--verbose",  # required by the CLI alongside stream-json in print mode
        "--dangerously-skip-permissions",
        "--max-turns",
        str(max_turns),
    ]
    # A hard dollar ceiling on the run. Redundant while runs bill $0 on the
    # subscription, but it caps the blast radius if an API key ever leaks into
    # the environment despite _extra_env stripping it. `:g` keeps whole numbers
    # tidy ("5" not "5.0") for the CLI.
    if max_budget_usd is not None and max_budget_usd > 0:
        cmd += ["--max-budget-usd", f"{max_budget_usd:g}"]
    # Schema-validated structured output (report_schema.py). The CLI exposes a
    # StructuredOutput tool to the agent, validates the submission (the model
    # sees a mismatch and retries), and returns the parsed object in the
    # result event's `structured_output` - composing fine with stream-json.
    if json_schema:
        cmd += ["--json-schema", json_schema]
    # Additional CLI settings for this run, passed as an inline JSON string.
    # Today this carries the PreToolUse guardrail hook (app/hookguard.py);
    # the CLI merges it with whatever the workspace's own settings say.
    if settings_json:
        cmd += ["--settings", settings_json]
    # The portal exposing itself to the run as an MCP server, so a decision only
    # a person can make can be asked *and answered* mid-run rather than parked
    # until the report. See app/portalmcp.py.
    #
    # Deliberately without `--strict-mcp-config`: strict would also switch off
    # any MCP server a project's own workspace configures, which is the
    # project's business and not this flag's. Ours is additive.
    if mcp_config:
        cmd += ["--mcp-config", mcp_config]
    # Continue an existing CLI session instead of starting fresh - this is how
    # a one-off task's follow-up message reaches an agent that remembers the
    # whole exchange. The CLI issues a NEW session id for the resumed
    # conversation (it forks), so the caller must store the id from each
    # result, not just the first one.
    if resume_session:
        cmd += ["--resume", resume_session]
    return cmd


async def run_claude(
    prompt: str,
    cwd: Path,
    model: str,
    timeout_min: int,
    max_turns: int = 100,
    on_event: Optional[EventCallback] = None,
    run_id: Optional[int] = None,
    resume_session: Optional[str] = None,
    json_schema: Optional[str] = None,
    settings_json: Optional[str] = None,
    mcp_config: Optional[str] = None,
    lock_dir: Optional[Path] = None,
    guard_url: Optional[str] = None,
) -> RunResult:
    """Run the agent, streaming its events to `on_event` as they happen.

    Uses `--output-format stream-json` rather than `json` so the portal can show
    what a run is doing while it is doing it; the final `result` event carries
    the same fields the single-shot `json` format returned.
    """
    cwd.mkdir(parents=True, exist_ok=True)
    # Remove any stale report from a previous run so a failed run can't
    # accidentally re-apply the last run's status/questions.
    stale_report = cwd / ".portal" / "report.json"
    stale_report.unlink(missing_ok=True)
    on_gemini = gemini.is_gemini(model)
    if on_gemini:
        # Refused before anything is spawned, with the words that say where to
        # fix it: a CLI that is missing or signed out fails every run the same
        # way, and the Settings card is the only place that changes.
        why_not = gemini.unavailable_reason()
        gemini_cmd = gemini.build_cmd(model, json_schema=json_schema)
        if why_not or gemini_cmd is None:
            return RunResult(ok=False, result_text=why_not or "Google's Antigravity CLI is not installed.")
        # The report schema carries over (`--json-schema`, measured on agy
        # 1.5.31). The other Claude-only arguments (hook settings, MCP config,
        # resume, max turns) have no counterpart here and are dropped - see
        # docs/gemini.md for what a Gemini run goes without. The write
        # guardrail is the exception: `guard_url` (hookguard.begin_gemini)
        # reaches the hook through the environment, and the hook itself is
        # the portal's plugin in the CLI's global config.
        if guard_url:
            gemini.ensure_guard_plugin()
        cmd = gemini_cmd
    else:
        cmd = build_cmd(
            model, max_turns, resume_session,
            max_budget_usd=_configured_budget_usd(), json_schema=json_schema,
            settings_json=settings_json, mcp_config=mcp_config,
        )
    # Two wrappers, and the nesting is load-bearing.
    #
    # Outermost: each run gets its own memory-capped cgroup scope where the
    # machine supports it, so a runaway tool inside the run cannot OOM the box -
    # and therefore cannot take the portal (and every other run) down with it.
    # See app/runlimit.py.
    #
    # Inside it: an exclusive kernel lease on the workspace, held for exactly as
    # long as the agent lives, so two agents can never share one git checkout.
    # It must be *inside* the scope. The scope is a sibling of the portal's own
    # service unit and survives a service restart; a lock holder outside it
    # would be killed by that restart while the agent kept working, releasing
    # the lease on a workspace that is still occupied - which is the exact
    # failure it exists to prevent. See app/worklock.py.
    #
    # Wrapped once and the result inspected, rather than asked twice: whether
    # the lease applied decides how this run's exit code is read, and two calls
    # are two chances for that to disagree with the argv actually spawned.
    inner = worklock.wrap(cmd, lock_dir)
    leased = inner is not cmd
    argv = runlimit.wrap(inner, run_id)
    # The five-hour meter as it reads before this run has spent anything. Paired
    # with the stamp in the `finally` below, it is the portal's only measurement
    # of what one of its own runs costs that window - which is what decides
    # whether a run is started into a window too full to finish in. See
    # app/headroom.py.
    #
    # Not for a Gemini run: it spends none of that window, and a pair of
    # readings around it would be averaged in as "a run costs nothing".
    if not on_gemini:
        headroom.stamp_start(run_id)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=gemini.spawn_env(_extra_env(), guard_url) if on_gemini else _extra_env(),
            # The prompt goes in here rather than in argv - see build_cmd. The
            # CLI reads it to EOF, so the pipe must be closed once written or
            # the run hangs before it starts.
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=STREAM_LINE_LIMIT,
            # Own process group: the CLI spawns children (shells, tools) that
            # inherit our pipes. Killing only the parent on timeout leaves them
            # alive holding stdout open, so the "timed out" path would block
            # until they finished anyway. See _kill_group.
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        return RunResult(ok=False, result_text=f"claude CLI not found: {exc}")

    if run_id is not None:
        _ACTIVE_PROCS[run_id] = proc
        # Write the scope name down before anything can go wrong with the run.
        # The registry above is in-memory and dies with this process; the scope
        # does not, so this row is the only handle a *later* portal process has
        # on an agent that outlived the one that started it. Without it the boot
        # sweep cannot tell a survivor from a corpse, and guessing wrong unlocks
        # an occupied workspace. See db._reconcile_orphaned_runs.
        db.set_run_scope(run_id, runlimit.unit_of(argv))
        # And the workspace it leases - but only where the lease actually
        # applied, which is what `leased` records and why it is read from the
        # argv we built rather than re-derived. This is the reaper's second
        # completion signal: `--close` keeps the lease out of everything the
        # agent detaches, so a free lease means a dead agent even when a preview
        # server it left behind is holding the scope above open forever. Writing
        # one for a run that took no lease would settle it the moment it
        # started. See worker._reap_adopted.
        if leased:
            db.set_run_lease(run_id, str(lock_dir))

    # Started, not awaited, and deliberately so: the prompt is far larger than
    # a pipe buffer (64 KiB on Linux; the busiest projects render past 120 KB),
    # so writing it to completion before reading stdout would deadlock the
    # first time the CLI emitted an event while we were still filling stdin.
    # A Gemini run reads its prompt as one NDJSON line rather than as raw text.
    feeder = asyncio.create_task(
        _feed_prompt(proc, gemini.stdin_payload(prompt) if on_gemini else prompt)
    )
    try:
        return await _supervise(
            proc, cwd, run_id, on_event, timeout_min, len(prompt), leased,
            translator=gemini.Translator() if on_gemini else None,
        )
    finally:
        feeder.cancel()
        # Closes the pair opened before the spawn. In the `finally` so a run
        # that timed out, was canceled or blew up still contributes its
        # measurement - those are the expensive runs, and leaving them out
        # would measure only the ones that went well.
        if not on_gemini:
            headroom.stamp_end(run_id)
        _forget(run_id)
        # The agent has exited, so anything still in its scope is something it
        # detached and meant to outlive it - a preview server, a tunnel. Move
        # those out before letting go of the scope name, or the scope never
        # empties and this finished run reads as alive forever. See app/strays.py
        # for why that ends in a project no run can ever be scheduled for.
        #
        # Ordering: `forget_scope` must come after, because it is what makes the
        # unit name unprotected, and `strays.evict` is the last thing that needs
        # it. The common case is a scope with nothing left in it, which costs one
        # `systemctl show` and one read.
        unit = runlimit.unit_of(argv)
        if unit:
            try:
                strays.evict(unit)
            except Exception:  # pragma: no cover - a sweep must never fail a run
                log.exception("Stray sweep failed for scope %s", unit)
        runlimit.forget_scope(run_id)


async def _feed_prompt(proc: asyncio.subprocess.Process, prompt: str) -> None:
    """Write the prompt to the CLI's stdin and close it.

    Every failure here is swallowed on purpose. A broken pipe means the CLI
    exited before reading the prompt, and whatever made it exit is already on
    its way out of stderr - raising here would replace that real diagnosis with
    a write error, which is how a "run crashed, see the log" with nothing
    useful in the log gets made.
    """
    if proc.stdin is None:  # pragma: no cover - only when stdin was not piped
        return
    try:
        proc.stdin.write(prompt.encode("utf-8"))
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError, OSError) as exc:
        log.info("Could not write the prompt to the CLI's stdin: %s", exc)
    finally:
        try:
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


# How often the supervisor re-reads a run's deadline while it waits on the
# streams. Only bounds how late a timeout can fire past a hold ending; it
# never makes one fire early.
_DEADLINE_TICK_SEC = 30


async def _supervise(
    proc: asyncio.subprocess.Process,
    cwd: Path,
    run_id: Optional[int],
    on_event: Optional[EventCallback],
    timeout_min: int,
    prompt_bytes: int = 0,
    leased: bool = False,
    translator: Optional["gemini.Translator"] = None,
) -> RunResult:
    """`translator` is set for a Gemini run (the Antigravity CLI): its events are re-told
    in Claude's shapes at the pipe, so everything below reads one dialect."""
    parsed: dict = {}
    raw_parts: list[str] = []
    raw_len = 0
    retries = apiretry.RetryLog()
    mem = _MemoryWatch(proc.pid, run_id, on_event)
    watcher = asyncio.create_task(mem.poll_forever())

    async def pump_stdout() -> None:
        nonlocal parsed, raw_len
        assert proc.stdout is not None
        while True:
            try:
                raw = await proc.stdout.readline()
            except (ValueError, asyncio.LimitOverrunError):
                # One oversized line; drop it rather than abandoning the run.
                log.warning("Dropping a stream-json line over %d bytes", STREAM_LINE_LIMIT)
                continue
            if not raw:
                return
            text = raw.decode(errors="replace")
            if raw_len < MAX_RAW_CHARS:
                raw_parts.append(text)
                raw_len += len(text)
            event = runlog.parse_line(text)
            if event is None:
                continue
            for event in (translator.feed(event) if translator is not None else [event]):
                if event.get("type") == "result":
                    parsed = event
                retries.observe(event)
                await _emit(on_event, event, runlog.render_event(event))

    async def read_stderr() -> bytes:
        assert proc.stderr is not None
        return await proc.stderr.read()

    # The wall clock counts running time only. A run on hold (app/midrun.py)
    # has its deadline pushed out by however long it has been held, so an hour
    # paused is not an hour closer to being killed. Re-read every tick rather
    # than fixed up front, because a hold can begin and end any number of
    # times while the run is up.
    streams = asyncio.ensure_future(asyncio.gather(pump_stdout(), read_stderr()))
    started = time.monotonic()
    budget = timeout_min * 60
    while True:
        if streams.done():
            _, stderr_b = streams.result()
            break
        remaining = budget + midrun.paused_seconds(run_id) - (time.monotonic() - started)
        if remaining <= 0:
            streams.cancel()
            watcher.cancel()
            await _kill_group(proc)
            return RunResult(
                ok=False, timed_out=True, result_text="Run timed out",
                oom_killed=mem.oom_killed, peak_memory_bytes=mem.peak_bytes,
                # A run that spent its whole wall-clock budget waiting on retries
                # looks identical to a runaway agent without this.
                retries=retries,
            )
        try:
            _, stderr_b = await asyncio.wait_for(
                asyncio.shield(streams), timeout=min(remaining, _DEADLINE_TICK_SEC)
            )
            break
        except asyncio.TimeoutError:
            continue

    # Read the scope one last time before anything is reaped. Without this the
    # answer depends on where the poll interval happened to fall: a run whose
    # last act was a memory kill would report a clean bill of health simply
    # because it ended between two polls.
    watcher.cancel()
    mem.read_once()
    await proc.wait()

    # A cancel SIGKILLs the group, which closes stdout and lands us here with a
    # non-zero return code. That is a deliberate stop, not a failure, so it gets
    # its own result flag rather than being reported as an error.
    if cancel_requested(run_id):
        return RunResult(ok=False, cancelled=True, result_text="Run canceled")

    stdout = "".join(raw_parts)
    stderr = stderr_b.decode(errors="replace")

    if not parsed:
        log.warning("No result event in claude stream output")

    # The workspace was already leased, so `flock` refused and the agent never
    # ran. Both halves of the test matter: the exit code alone would misread an
    # agent that happened to end on 75 as a refusal, and `--conflict-exit-code`
    # is only trustworthy on a spawn we actually wrapped. A refusal produces no
    # stream at all, which is what `not parsed` checks.
    lock_conflict = leased and proc.returncode == worklock.CONFLICT_RC and not parsed

    is_error = bool(parsed.get("is_error"))
    result_text = str(parsed.get("result", "") or "")
    # Only treat as rate-limited on an actual failure; agent output legitimately
    # mentioning "rate limits" must not trigger a backoff.
    failed = is_error or proc.returncode != 0
    # An expired login is checked first and wins: "this login reached its time
    # limit" holds both "limit" and "reach", and read as a usage limit it armed
    # a flat hour's backoff that also swallowed manual runs (app/cliauth.py).
    if translator is not None:
        # A Gemini run says nothing about the Claude login or the Claude
        # allowance, so it must neither arm nor clear the holds built on them:
        # a Gemini success clearing an expired-Claude-login hold would send
        # every scheduled run back into the wall. Its own two failures are put
        # into words on the run instead.
        auth_failed = rate_limited = False
        if failed:
            result_text = _gemini_failure_text(proc.returncode, result_text, stderr)
    else:
        auth_failed = failed and cliauth.looks_like_auth_failure(result_text, stderr)
        rate_limited = failed and not auth_failed and _hit_a_usage_limit(retries, result_text, stderr)
        if auth_failed:
            cliauth.note_failure(result_text or stderr)
        elif not failed:
            cliauth.note_ok()

    report, report_source = _pick_report(parsed, cwd)
    if report_source in ("structured", "recovered"):
        # With structured output the CLI's `result` string is the raw JSON the
        # StructuredOutput call submitted; stored as a run summary it reads as
        # noise. The report's own summary bullets are the human line - and when
        # there are none, an EMPTY line still beats the JSON. This used to only
        # overwrite when bullets existed, which is why every reflect run (they
        # legitimately report `summary: []`) wore a JSON blob as its summary.
        result_text = _human_summary(report)

    # The CLI could not parse the StructuredOutput call and substituted its
    # `__unparsedToolInput` placeholder. Whatever the fallbacks produced above,
    # the one thing that must not happen is the placeholder's JSON reaching the
    # project page as this run's summary and journal entry - which is exactly
    # what it did on run 897. Say what happened instead.
    unreadable = unparsedreport.is_unparsed(parsed.get("structured_output"))
    if unreadable and report_source not in ("structured", "recovered"):
        bullets = report.get("summary") if isinstance(report, dict) else None
        if isinstance(bullets, list) and bullets:
            result_text = "; ".join(str(b) for b in bullets)
        else:
            result_text = unparsedreport.failure_note(parsed.get("structured_output"))

    usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else None
    _record_usage(run_id, usage, prompt_bytes)

    return RunResult(
        ok=not is_error and proc.returncode == 0,
        usage=usage,
        prompt_bytes=prompt_bytes,
        session_id=parsed.get("session_id"),
        cost_usd=parsed.get("total_cost_usd"),
        num_turns=parsed.get("num_turns"),
        result_text=result_text,
        raw_stdout=stdout,
        raw_stderr=stderr,
        report=report,
        report_source=report_source,
        is_rate_limited=rate_limited,
        auth_failed=auth_failed,
        retries=retries,
        oom_killed=mem.oom_killed,
        peak_memory_bytes=mem.peak_bytes,
        lock_conflict=lock_conflict,
        report_unreadable=unreadable,
        subtype=str(parsed.get("subtype")) if parsed.get("subtype") else None,
    )


class _MemoryWatch:
    """Polls a run's cgroup while it runs, so the portal can say "a command in
    this run was killed for using too much memory" instead of leaving the agent
    holding an unexplained `Killed`.

    Polled rather than read once at the end because the cgroup is gone the
    moment the last process in it exits - by the time `proc.wait()` returns
    there is nothing left to read. Two small file reads every 15s is a price
    worth paying to never lose the fact.

    The kill is announced into the run's live event stream the first time it is
    seen, not only in the final result: on a run that goes on to succeed the
    result never mentions it, and a swallowed OOM is exactly the silent failure
    that made this bug take five service restarts to notice.
    """

    INTERVAL_S = 5

    def __init__(
        self,
        pid: int,
        run_id: Optional[int],
        on_event: Optional[EventCallback] = None,
    ) -> None:
        self.pid = pid
        self.run_id = run_id
        self.on_event = on_event
        self.oom_killed = False
        self.peak_bytes: Optional[int] = None
        self._announced = False
        self._cgroup: Optional[Path] = None

    def read_once(self) -> Optional[runlimit.Sample]:
        # The path is resolved through /proc/<pid> once and then kept: /proc
        # stops answering the moment the process is reaped, and the last read -
        # the one that catches a kill in a run's final seconds - happens after
        # that.
        if self._cgroup is None:
            self._cgroup = runlimit.cgroup_for(self.pid, self.run_id)
        if self._cgroup is None:
            return None
        got = runlimit.read_sample(self._cgroup)
        if got is None:
            return None
        if got.peak_bytes is not None:
            self.peak_bytes = got.peak_bytes
        if got.oom_kills > 0:
            self.oom_killed = True
        return got

    async def poll_forever(self) -> None:
        while True:
            try:
                self.read_once()
            except Exception:  # noqa: BLE001 - diagnostics must never kill a run
                log.exception("Memory watch failed for run %s", self.run_id)
                return
            if self.oom_killed and not self._announced:
                self._announced = True
                note = runlimit.kill_note(peak=self.peak_bytes)
                log.warning("Run %s: %s", self.run_id, note)
                await _emit(self.on_event, {"type": "portal_oom"}, [f"! {note}"])
            await asyncio.sleep(self.INTERVAL_S)


def _human_summary(report: Optional[dict]) -> str:
    """One line of prose for a report, for the run list and the failure note.

    The summary bullets are the line Wes reads, so they come first. A report
    with no bullets but a journal entry falls back to that entry's heading,
    which is written to be exactly this: the one line that says what the run
    did. Anything else yields "" rather than a JSON blob - the caller stores
    this as the run's summary, and a blank cell is honest where a serialized
    object is just noise wearing a summary's clothes.
    """
    if not isinstance(report, dict):
        return ""
    bullets = report.get("summary")
    if isinstance(bullets, list) and bullets:
        return "; ".join(str(b) for b in bullets)
    entry = report.get("journal_entry_md")
    if isinstance(entry, str):
        for line in entry.splitlines():
            line = line.strip().lstrip("#").strip()
            if line:
                return line
    return ""


def _pick_report(parsed: dict, cwd: Path) -> tuple[Optional[dict], Optional[str]]:
    """The run's report: schema-validated structured output when the CLI
    returned one, else what can be rescued from an unparseable one, else the
    legacy .portal/report.json file.

    The file stays accepted forever, not just for one migration run - a run
    that dies short of calling StructuredOutput, an older prompt, or a spawn
    made without the schema flag can still report the old way. When both
    exist the structured one wins: it is the one the CLI validated.

    The `__unparsedToolInput` placeholder is emphatically NOT a report, even
    though it is a dict and arrives in the same field. Accepting it cost run
    897 its entire report; see app/unparsedreport.py. Neither is an argument
    envelope - `{"parameter": "<the report as a JSON string>"}` - which cost
    runs 962, 973 and 976 theirs, with no placeholder key to give it away."""
    structured = parsed.get("structured_output")
    if unparsedreport.is_unparsed(structured):
        recovered = unparsedreport.recover(structured)
        if recovered is not None:
            return recovered, "recovered"
    elif isinstance(structured, dict):
        unwrapped = unparsedreport.unwrap_envelope(structured)
        if unwrapped is not None:
            # Logged rather than journaled: the unwrap is lossless, so a note on
            # the project page would be noise - but if this shape becomes the
            # norm the log is where it shows up.
            log.warning(
                "Report arrived wrapped in {%s}; unwrapped it",
                ", ".join(sorted(structured)),
            )
            return unwrapped, "recovered"
        return structured, "structured"
    file_report = _read_report(cwd)
    if file_report is not None:
        return file_report, "file"
    return None, None


def _read_report(cwd: Path) -> Optional[dict]:
    report_path = cwd / ".portal" / "report.json"
    if not report_path.exists():
        return None
    try:
        return json.loads(report_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("Could not read report.json: %s", exc)
        return None
