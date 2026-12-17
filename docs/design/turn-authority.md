# Turn authority: per-skill tool allowlist in the nanobot fork (MIT-1827)

Status: steps 0–5 built (golden requests; the value; registry enforcement; admission; join barrier; recovery and ask_user). Base branch `ziggy-main`. Replaces
the approach on the MIT-1827 PR branch. Amended after step 0: see "Amendments after step 0" at the end.

## Problem

Today the tool ceiling travels as inbound message metadata (`allowed_tools`, `read_only`). Every path that starts
or continues a turn has to remember to copy it. Three review rounds found eight paths that did not. The fix is
structural. Authority is resolved in one place, stored with the session, and checked at each enforcement point.
No path copies it by hand.

## 1. One value

New module `nanobot/agent/turn_authority.py`. It owns all of the following:

| Name | What it is |
|---|---|
| `TurnAuthority` (frozen dataclass) | `tools: frozenset[str] \| None` (None = no list), `read_only: bool`, `skill: str \| None`, `origin_task_id: str \| None` (provenance for logs only, never read for ownership, not part of equality), `hosted_denied: bool` (set only by the auxiliary value; never stored) |
| `UNRESTRICTED`, `HOSTED_DENIED` | Singletons. `UNRESTRICTED.is_unrestricted` is true. `HOSTED_DENIED` removes every provider-hosted or configured tool from the final provider list and keeps the entries the call site passes itself; it filters nothing in the registry. |
| `restricts_registry`, `hosted_denied`, `is_unrestricted` | Two separate predicates. `restricts_registry` (an allowlist, `read_only` or a skill binding) is what narrows the registry's definitions and execution and denies `MINTING_TOOLS`. `hosted_denied` acts only on the provider list. `is_unrestricted` means neither. `HOSTED_DENIED` intersected with a real restriction keeps that restriction. The registry tests `restricts_registry` before calling any authority helper, so a turn without one does no new work. |
| `TurnAuthority.intersect(other)` | The only combining operation. Sets intersect, `read_only` ORs, and different non-null skills refuse. The result is never wider than either input. |
| `allows(name, tool_is_read_only)`, `filter_definitions(defs)`, `filter_provider_tools(call_site_tools, added_tools)` | Checks used by the enforcement points. The provider filter takes its two sources separately, because names cannot tell a configured function from the call site's own: `call_site_tools` is what the call site passed (`None` when the provider does not send it, as Codex does when configured tools replace it), `added_tools` is everything the provider or its configuration adds. The result is the provider's concatenation, call site first. `hosted_denied` drops every added entry. A registry restriction checks call-site functions against the allowlist and `MINTING_TOOLS` (`read_only` was already applied by the registry) and checks added entries strictly: they stay only when the allowlist names them (hosted tools by their `type`, keeping the branch's `hosted_tool_name`), never on `read_only` (nothing proves an added tool side-effect free), and never under a minting name. Added entries named in `keep_names` stay (Bedrock's placeholder tool). Unrecognised entries go on a restricted call. |
| `for_auxiliary()` | Returns `UNRESTRICTED` for an unrestricted turn and `HOSTED_DENIED` otherwise. Used by title, evaluator, structured output and runner finalize; not by consolidation (§4d). |
| `TurnGrant` | A request to narrow a turn: `{skill, allowed_tools, read_only}` under inbound metadata key `turn_grant`. Only minting sites create one: the Work hub, Work REST create, and the cron work runner. Channel adapters drop a client-supplied `turn_grant`. A grant can only narrow. |
| `AuthorityRefused` | Raised when the authority cannot be resolved. |
| `MINTING_TOOLS` | Tools that start turns outside the session: `send_session_message`, `schedule_work`, `cron`, plus Work connector create/schedule tools matched by MCP original name. They are denied on every restricted turn, even when the allowlist names them. |

`read_only` moves into this value. The `read_only` metadata key and `read_only_turn()` are no longer read by the
registry. Workspace scope stays separate (see section 9).

## 2. One admission point

`AgentLoop._admit_turn_authority(ctx)` is called in `_restore_turn` once the session is loaded. It calls the pure
function `turn_authority.resolve(stored, grant, inherited, skills)`, where:

- **stored** is `session.metadata["turn_authority"]`: `{v, skill, tools, read_only, origin_task_id}`. It is
  written with `SessionManager.update_session_metadata(..., fsync=True)` before the first model call of any
  restricted turn. Because it lives in the session file, recovery Continue, ask-user answers, subagent
  announcements, plain messages and restarts all go through admission and read it. The incoming message is
  never trusted for it. A session with a stored skill keeps that skill no matter who writes into it.
- **grant** is the message's `turn_grant`, if a minting site attached one.
- **inherited** is the parent's authority. Only subagents pass it, explicitly.
- **skills** is the live `SkillsLoader`, so the disabled set is current. When a skill is named, admission
  re-reads it on every turn. A missing, disabled or unreadable skill, or malformed `allowed-tools`, raises
  `AuthorityRefused`. The skill's current list is intersected with the stored snapshot: editing a skill can narrow
  running tasks but never widen them.

The result is `stored ∧ grant ∧ inherited ∧ current skill list`, and it goes on `ctx.authority`. A refusal is
held, not raised, so command dispatch still runs (`/stop` never depends on skill resolution). `_build_turn`
raises it before any model call. The error path then marks the Work row failed. The cron runner maps it to
`CronRunFailedError`, which fixes finding 8. Validation at create time in the hub, REST and cron stays, but
only to report a bad skill early. Admission is the one point that decides.

## 3. Joins and inheritance

**Joins use a barrier, not an intersection.** `_drain_pending` already treats a workspace-scope mismatch as a
FIFO barrier (`loop.py` near 2332). The same check is extended:
`resolve(...)` for each pending message must equal the running turn's authority, or the message waits for its
own turn. It applies to every pending message, not just `is_user_input`, so subagent results are covered too.
Why a barrier: intersecting would change the tool list partway through a turn. That breaks the prompt cache and
the model's plan, and the provider context would need updating as well. A barrier reuses code that works today.
Within one session every message resolves to the stored authority anyway, so the barrier rarely triggers.

**Inheritance always intersects and never widens. It never transfers ownership.**

| Child | Rule |
|---|---|
| Inline or background subagent | `_SubagentOrigin.authority` is set from `RequestContext.authority`. The child's `RequestContext(authority=...)` uses it. The child registry already has no `spawn`. |
| Subagent announcement, timeout notice | No copying. It lands in the parent session, where admission applies the stored authority. |
| Session message to another session | Refused when the turn is restricted (in `MINTING_TOOLS`). Messages *into* a scoped session get its stored authority. |
| Scheduled work, cron, Work connector create | Refused when the turn is restricted. |
| Ask-user answer, recovery Continue | The session's stored authority. |

`work_task_id` stays exactly as on base: only minting sites set it, and only for the task's own session.
`_record_work_outcome` keeps reading only that. The branch's copying of `work_task_id` into session messages
and announcements is removed. That copying caused the regression for unscoped tasks.

## 4. Enforcement points

| Surface | Owner | How authority arrives |
|---|---|---|
| (a) Tool definitions offered | `ToolRegistry.get_definitions` | `RequestContext.authority`, a typed field rather than metadata parsing |
| (b) Execution | `ToolRegistry.prepare_call_ex` | `RequestContext.authority`, checked before coercion, with the denial text kept from the branch |
| (c) Final provider tool list | `LLMProvider._apply_tool_authority(body)`, called as the **last** step of every request builder, after the `extra_body` merge, default hosted tools and hosted-search rewrites (openai_compat chat and Responses paths, xai_grok, codex, bedrock). It filters whatever the final list is: for codex that is the configured `extra_body.tools` when set, since they replace the function tools today. For bedrock it filters `toolConfig.tools` and a `tools` list inside `additionalModelRequestFields` (where `extra_body` lands), and keeps the placeholder tool Bedrock adds when history holds tool calls | Explicit `tool_authority=` keyword on `chat_with_retry` / `chat_stream_with_retry` (FallbackProvider forwards it) |
| (d) Auxiliary calls | Each call site | Consolidation: the **turn's** authority, because it reuses the turn's prompt prefix for the cache; it sends the same filtered definitions the turn's own calls send. Title, evaluator, structured output and runner finalize: explicit `tool_authority=ctx.authority.for_auxiliary()` (`HOSTED_DENIED` on a restricted turn), which keeps the function definitions the call site passes (the evaluator's own function tool is a structured-output device run by harness code, not a registry tool) and removes every provider-hosted or configured tool. The title path takes it from `TurnCompleted.context`, captured before the turn's scope resets. Suppression happens only in the provider helper of (c): passing `tools=[]` does not suppress hosted tools on any provider path (the step 0 goldens show identical bodies for `None` and `[]`) |

Where a contextvar stays:
- `RequestContext` is already the per-turn contextvar, and tools call back into the registry (`schedule_work`,
  `work_app_publish`), so an explicit parameter cannot reach execution. It is bound and reset in
  `_run_agent_loop`'s `finally`. Subagents bind their own.
- Inside a provider, `_run_chat_with_retry` sets a call-scoped contextvar and resets it in the same frame. This
  avoids changing about 15 `chat()` signatures.
- The provider keyword defaults to `None`, which means "read `RequestContext.authority`, else
  `UNRESTRICTED`". That is a backstop only. Every known call site passes the value.
- The branch's `_current_turn_allowed_tools` contextvar is deleted.

Fail-closed provider guard: a provider class sets `enforces_tool_authority = True` once it calls the helper. On a
restricted call, the base class refuses when `may_add_hosted_tools()` is true and the provider has not set that
flag.

## 5. The unscoped path stays as production does it today

- A session with no `turn_authority` key, a message with no `turn_grant` and no inherited authority give the
  `UNRESTRICTED` singleton. That path calls no loader, writes nothing to the session and takes no new branch.
- Every enforcement helper starts with `if authority.is_unrestricted: return input` and returns the same object.
- Auxiliary calls under `UNRESTRICTED` keep today's behaviour exactly as the goldens record it, including any provider default or configured hosted tools.
- Proof:
  - **New golden tests, committed to `ziggy-main` before any feature code.** They record the final provider
    request body (openai_compat Chat and Responses with `extra_body.tools` and default tools, and xai) for: a plain
    turn, a turn with a tool call, a queued join, an ask-user resume, a recovery Continue, and title generation.
  - Existing tests that must stay green unchanged: `tests/agent/test_prompt_tools_cache_bytes.py`,
    `test_context_prompt_cache.py`, `tests/tools/test_tool_registry.py`, `tests/providers/test_extra_body_config.py`,
    `test_openai_responses.py`, `tests/agent/test_runner_injections.py`, `test_loop_recovery.py`,
    `test_ask_user_resume_table.py`, `tests/session/test_webui_titles.py`, `test_recovery.py`,
    `tests/tools/test_session_messages_tool.py`, `tests/agent/test_read_only_turns.py`.

## 6. What is cut ("refused when scoped")

- Scoped turns cannot message other sessions, schedule work, create cron jobs or create Work tasks through the
  connector. This removes all propagation through recipients, timeouts and schedules.
- An interactive `$skill` mention does not narrow anything. It injects instructions, as in production. Only
  minting sites create a restricted authority, so only Work and cron sessions ever hold one.
- A session holds at most one skill. A grant that names a different skill is refused, not intersected.

## 7. Existing options

| Option | What it does | Used? |
|---|---|---|
| Agent Skills spec `allowed-tools` | "Pre-approved tools the skill may use", marked experimental. In Claude Code it grants pre-approval; it does not restrict. | Field name and syntax used. We give it ceiling semantics; noted as a difference from the spec. |
| Claude Code subagent `tools` / `disallowedTools` | An allowlist per agent definition, fixed when the agent is created; it inherits all tools if omitted; the spawn tool can be withheld. | Used as the model: authority is fixed at creation and children get a subset. |
| OpenAI Agents SDK MCP `tool_filter` (static allow/block, or a callable on context); Responses hosted MCP `allowed_tools` | Filters at the tool-source boundary, configured per agent or server. | Rejected as the main mechanism: it filters one source, not the final merged list or hosted defaults. The idea of filtering the final list is used. |
| LangGraph | Tools bound per node and graph; no permission model. | Rejected: nothing to adopt. |
| Upstream HKUDS/nanobot | Skills are injected context only; `allowed-tools` is not enforced. | Nothing to reuse; base behaviour kept for unscoped turns. |
| Object capabilities: attenuate on delegation | A held authority can only be narrowed when passed on, and can't be forged from ambient state. | Used: `intersect` is the only combinator, and authority comes from the session, not from ambient metadata. |

## 8. Build plan

**Keep from the branch:**
- `normalize_allowed_tools`, `AllowedToolsError`, the denial message and `hosted_tool_name` (`allowed_tools.py`).
- `skill_allowed_tools`, `skill_frontmatter_is_unparseable` and `skill_exists` (`skills.py`).
- The Work `skill` column, cron `payload.skill` serialisation, and create-time validation in the hub and REST.
- Tests: parser tests (`test_skill_allowed_tools.py` about lines 384–551), registry tests (about 146–292, ported to
  set `authority`), Work create rejection tests, cron serialiser round trip.

**Delete:**
- `resolve_skill_turn_metadata` and the `allowed_tools` key from `build_skill_turn_metadata`.
- The `request_context.py` allowlist contextvar.
- The ad hoc provider filters.
- In the subagent code: `_inherited_allowed_tools`, `_inherited_work_task_id`, `allowed_tools_list`, and the
  announcement metadata.
- All of the `session_messages.py` changes.
- The cron `_fail_missing_skill` precheck path.
- The scoping on the hub's cancel path.
- Tests that assert metadata copying.

Steps, in order. Each test uses real objects (AgentLoop, SessionManager, SkillsLoader on `tmp_path`, WorkStore,
provider classes with an `httpx.MockTransport`). Each must fail when its one mechanism line is reverted; record
that check in the PR.

| # | Step | Proving test |
|---|---|---|
| 0 | Golden unscoped request bodies on `ziggy-main` | goldens pass before and after every later step |
| 1 | `turn_authority.py` value, intersect, serialise | intersect never widens; round trip; skill mismatch refuses |
| 2 | `RequestContext.authority`; registry reads it; `read_only` migrated | registry and read-only tests through `authority` |
| 3 | Admission and session persistence | plain message into a scoped Work session is scoped; new loop on the same directory is still scoped; skill deleted → refused and row failed; `/stop` still delivered |
| 4 | Join barrier | scoped message queued during an unscoped turn runs as its own turn; equal authority still joins |
| 5 | Recovery and ask-user | `_queue_continuation` turn and a parked-answer turn get the stored authority |
| 6 | Provider final list | for each provider class: deny-all with `extra_body.tools` and defaults sends no tools (Bedrock keeps only its placeholder); an unwired provider refuses |
| 7 | Auxiliary calls | title after a scoped turn sends no hosted or configured tools; consolidation after a scoped turn sends the turn's filtered definitions; unscoped auxiliary calls match the goldens |
| 8 | Children and minting tools | inline and background child limited; `send_session_message`/`schedule_work` denied when scoped; an unscoped recipient finishing first leaves the sender's task untouched |
| 9 | Minting sites and MIT-2246 | `work.create` with `allowed_tools`/`read_only` (no skill) is scoped; cron refusal raises `CronRunFailedError` |

Round-three findings mapped to the design:

| Finding | Fixed by |
|---|---|
| 1 `work_task_id` copied to recipient | §3 ownership rule; step 8 |
| 2 join drops ceiling | §3 barrier; step 4 |
| 3 configured hosted tools | §4c; step 6 |
| 4 no common admission; `$skill` | §2; §6 cut; step 3 |
| 5 recovery and ask-user | §2 stored authority; step 5 |
| 6 `schedule_work` | §6 cut; step 8 |
| 7 title generation | §4d; step 7 |
| 8 cron refusal counted as success | §2 refusal mapping; step 9 |

## 9. `read_only` and workspace scope today

- **`read_only` has the same holes,** and this design closes them:
  - A plain message or session message into a read-only Work session runs with no restriction, because
    `read_only` is message metadata only.
  - Configured `extra_body` hosted tools are not filtered on read-only turns.
  - A subagent's `RequestContext` drops `read_only`. Today that is masked only because `spawn` is not marked
    read-only. (Closed in step 2: children inherit the parent's authority.)
  - The join check ignores `read_only`.
- **Workspace scope does not have them.** Its ceiling is operator configuration, checked by
  `enforce_workspace_scope_ceiling` on every path. It is already stored in the session (`persist_message_scope`),
  and a join barrier already exists. It is a *selection* the user may change, not an attenuation, so it stays a
  separate mechanism. This design copies its pattern: stored in the session, resolved at the turn boundary,
  barrier on join.

## Open questions for the owner

1. Should editing a skill to widen its `allowed-tools` reach tasks that are already running? Proposed: no, only new tasks.
2. Is it acceptable that skill-scoped runs can never message sessions or schedule work, until someone needs that?
3. Should an interactive `$skill` ever narrow a chat? Proposed: no.

## Amendments after step 0

Step 0's goldens (`tests/providers/test_unrestricted_request_goldens.py`) showed four places where this design and
the code disagreed. Decisions:

1. **Bedrock.** The provider helper handles Bedrock's shape: `toolConfig.tools` plus `additionalModelRequestFields`
   (configured `extra_body` is deep-merged there). The placeholder tool Bedrock adds when the history holds tool
   calls is protocol plumbing the model cannot act with; it stays on restricted turns (`keep_names`). §4c.
2. **Codex.** Configured `extra_body.tools` replace the function tools today. That stays; the helper filters
   whatever the final list is. §4c.
3. **Auxiliary calls.** §4d's single rule is replaced: consolidation takes the turn's authority; title,
   evaluator, structured output and runner finalize take `HOSTED_DENIED` on restricted turns (renamed from
   `NO_TOOLS`; it removes hosted and configured provider tools and keeps the call site's own function
   definitions); unrestricted turns keep every auxiliary call exactly as the goldens record.
4. **`tools=[]`.** It does not suppress hosted tools on any path, so suppression only ever happens in the
   provider-side helper (§4c). §4d says so.

Also settled while building steps 1 and 2:

- `origin_task_id` takes no part in equality, so `intersect` is commutative and the step 4 join barrier compares
  only what limits a turn.
- A skill with no `allowed-tools` key means **no allowlist filter**, not "unrestricted". The authority still names
  the skill, so the session stays bound to it: the binding is stored with the session, the skill is resolved
  again every turn (and narrows the turn if the skill later gains a list), a turn for a different skill refuses,
  and `MINTING_TOOLS` stay denied in the skill session (§6).
- `restricts_registry` and `hosted_denied` are separate predicates (review of steps 1-2): `HOSTED_DENIED` alone
  leaves the registry untouched, minting tools included, and only empties the provider-added part of the list.
- Tool names follow one identifier rule wherever an authority holds them: ASCII letters, digits and `_ - . :`, at
  most 64 characters, at most 128 names. A grant or skill value is split on commas and whitespace first and each
  token is checked; a stored entry is never split, so a tab, newline, non-breaking space or comma inside it
  refuses. 64 is the function-name limit of OpenAI-shaped APIs and the MCP wrapper's own limit; 128 is the most
  tools one such request carries. Anything outside refuses (`AuthorityRefused`).
- `MINTING_TOOLS` are hidden and refused on every restricted turn, including a `read_only` turn whose minting tool
  declares itself read-only. The Work connector tools matched by MCP original name are `work_schedule_create`
  and `work_schedule_update`.
- A turn with an allowlist hears only the allowlist denial for an unknown tool name: no suggestion and no list of
  the registry.
- Step 2's bridge from the `read_only` message-metadata key sits in `RequestContext.__post_init__`, not in the loop:
  five places build a `RequestContext` (the turn, the queued-join drain, user shell commands, the runner's
  default and subagents), and existing tests build it directly with the key. It only narrows (it intersects with
  any explicit authority). Step 3 removes it when admission sets `authority` explicitly.

Settled while building step 3 (admission):

- **Order.** `_admit_turn_authority` runs in `_restore_turn` right after the session is loaded. The MIT-2406
  held-redelivery drop runs earlier, in `run()` and at the top of `_dispatch_one`, so a redelivery the session
  already holds never reaches admission: it mints, changes and refuses nothing.
- **The legacy `read_only` key.** The Work hub and the scheduled Work runner still send `read_only` in message
  metadata (step 9 turns them into grants). Clients can no longer set it (below), so admission treats it as a
  trusted grant with `read_only=True` and stores it. A read-only Work session therefore stays read-only for every
  later message in it, which closes the §9 hole.
- **Client input.** `turn_grant`, `turn_authority` and `read_only` are dropped at every client-facing channel entry
  point, where `_inbox_redelivery` already was: `BaseChannel._prepare_message` (every channel, WebSocket included)
  and Signal's own `_handle_message`, which skips it.
- **Storage.** The stored form is written only when the admitted value differs from it, with
  `update_session_metadata(..., fsync=True)`, or a full fsynced save when the session has no file yet. The file is
  written first and the session object changed after, so a failed write leaves nothing a later turn would take for
  already stored. An ephemeral turn keeps its authority on the turn only, never on the session object, so no save
  can write it. An unrestricted session never reaches the write: no key, no extra save, no fsync.
- **Other writers.** In one gateway process there is one `SessionManager` (built in `gateway_runtime`, passed to
  the loop, the channels, the WebUI turn coordinator and recovery), and the loop's `_store_turn_authority` is the
  only writer of the key. Two cases can still hold a copy that is behind the file: another process on the same
  sessions directory (the CLI, the API server, the SDK) and an older object of this process kept by a background
  task after `invalidate` (for example `/new`). Each session object records the file it last read or wrote (inode,
  mtime, size). Admission compares it with one `stat`; only when it differs is the metadata record read, under the
  session-file lock, and the narrower value kept. Every full save does the same merge under the lock, so a save
  never drops or widens a stored authority (two different skills become a value that refuses).
- **Damaged metadata.** A session file whose outer `metadata` is not an object loads (in load, repair, the metadata
  reads, metadata updates and `Session` itself) with a turn authority that refuses, instead of as empty: the record
  may have held a restriction. Every later write keeps it; the user starts a new chat.
- **Privacy.** The stored authority is runtime enforcement state: `public_session_metadata` drops it, so SDK
  snapshots and the session list never show it.
- **Refusal.** A refusal is held on the turn (`DENY_ALL` on `ctx.authority`, the error in
  `ctx.authority_refusal`), so the safe controls still dispatch: `/help`, `/stop`, `/status` and `/restart`, none of
  which sends a model request or runs a tool. Every other command (`/new`, `/compact`, `!cmd`, ...) gets the
  refusal, on the turn path and beside a running turn. In a WebUI chat in its own session the way out is a new
  chat, and the refusal sentence says so. Elsewhere (a direct message on a chat network reaches the same session
  key every time; unified routing shares one key) there is no new chat: the sentence says the conversation stays
  blocked until the person who runs the assistant resets it.
  `/new` does not unbind: it keeps the session's binding, so it cannot escape a restriction that is still valid (a
  skill that is only unreadable for a moment refuses too). A skill file that cannot be read or decoded refuses like a
  missing skill. `_build_turn` raises it before anything else. The turn then
  ends with stop reason `authority_refused`: the refusal sentence is its reply (published on WebSocket too, unlike
  `error`; turn outcome `failed`, failure kind `authority`), the work stage marks the Work row failed (the
  scheduled runner reads that back and raises `CronRunFailedError`), and nothing the model reads is added to
  history. The caller closes the message's inbox receipt as for any completed turn. (Changed in the step 5
  review: the refusal is now stored as a command reply before the receipt closes; see "Refusal durability" under
  step 5. The step 3 text said a crash before the close redelivers the message once; it is now recognised as
  finished, like an answered turn's.)
- **Operator recovery for a fixed-key session: open follow-up.** No host command deletes or resets one session by
  key today. `nanobot sessions` has only `restore-workspace` and `backfill-transcripts`; the WebUI delete route
  takes WebUI chats only; `SessionManager.delete_session` is reachable from the SDK (`sessions.delete`), but an SDK
  script is a second process, and the running gateway's cached copy of the session would write the file back. The
  gap: a `nanobot sessions delete <key>` (or reset) that the running gateway honours (or that requires it stopped),
  after which the same key is admitted again as a new session. Not built in this step.
- **User shell commands.** The session's authority limits everything that runs in it. `!cmd` runs `exec` only after
  the registry's authority check, with the same denial sentence and audit row as a call the model makes; a refused
  session refuses it.
- **The bridge is gone.** `RequestContext.__post_init__` no longer reads the `read_only` key; `read_only` reaches a
  context only through the admitted authority.
- **First-message model choice (MIT-2407).** Admission runs before the choice is applied; a refused turn strips the
  choice and stores none.
- **Left to later steps.** A refused recovery Continue returns to `awaiting_user` with its receipts (step 5). Under
  unified routing the authority belongs to the shared session key, so it applies to every channel routed there.

Settled while building step 4 (join barrier):

- **The one join point.** A message joins a running turn only through `_drain_pending` (the runner's injection
  callback between model steps, and its terminal wait for subagent results). There the barrier asks
  `AgentLoop._joins_running_turn`: the message's own authority, resolved as admission would resolve it (the
  session's stored value brought up to date with its file by the step 3 `stat` check, and the message's grant or
  legacy `read_only` key), must equal the running turn's (`origin_task_id` takes no part). It writes nothing. It
  runs for every pending message, subagent results and session messages included, before the workspace-scope
  check. A held message, and everything behind it (FIFO), waits for its own turn, whose admission resolves and
  stores it. An unrestricted session pays one `stat` per pending message and reads nothing.
- **Every path, and what covers it.** Each arrival while a turn runs, the authority it gets, where that is
  decided, and the test that shows it. Test files: `tests/agent/test_turn_join_barrier.py` (JB),
  `tests/channels/test_restart_inbox_redelivery.py` (RR), `tests/agent/test_turn_admission.py` (TA),
  `nanobot/channels/websocket/tests/test_websocket_channel.py` (WS). "Traced" means read in the source, not tested
  for authority.

  | Path | Authority | Where | Covered by |
  |---|---|---|---|
  | Follow-up injected between model steps | Its own; joins only if equal | the barrier in `_drain_pending` | JB: scoped message held, equal joins, narrowing held, refusal, removed skill, FIFO |
  | Under unified routing, a message from another chat or channel into the shared key | Same: one stored value for the shared key | the barrier | JB: unified held and joined (same channel; a different channel is also held by the workspace-scope barrier) |
  | Subagent result into a waiting parent (terminal wait) | Same | the barrier | JB: a real child of a restricted parent joins; a synthetic result after a narrowing is held |
  | Session message, session reply timeout (`system`, user role) | Same | the barrier | JB: both held after a narrowing, behind a turn a session message started (behind a WebSocket turn the workspace-scope check, which is per channel, already holds them) |
  | Follow-up with attachments | Same: the barrier runs before the attachment conversion | the barrier | traced, not tested |
  | Held by the barrier, or not injectable (commands, `/compact`, internal and recovery continuations, cron and local-trigger turns) | Its own turn's admission | `_restore_turn` | held: JB; the not-injectable kinds: traced, not tested |
  | Command beside the turn (`_dispatch_command_inline`) | Its own, not stored; never joins | `_command_authority` (step 3) | TA |
  | Cron or local-trigger turn into a busy session | Deferred or queued, then its own admission; never injected (`owns_turn`) | `_restore_turn` | traced, not tested |
  | Work hub message into a busy session (legacy `read_only`) | Its own: the key counts as a grant at the barrier | the barrier, then `_restore_turn` | RR: held, then scoped after a restart |
  | `process_direct` (CLI, API, SDK, Work runner, cron work, dream) | Waits on the session lock; has no pending queue, so it is never joined and nothing joins it, `ephemeral=True` included | `_restore_turn` | traced, not tested |
  | Temporary Chat turn (ephemeral by its non-persistent policy, run by the normal session worker with a pending queue) | Its follow-ups meet the barrier like any other; the turn itself is never restricted (below) | the barrier | WS: no grant reaches it and `spawn` is disabled; the join itself: traced, not tested |
  | Ask-user answer | A parked question means no turn runs, so it is its own turn; a reply that arrives while a turn runs is a follow-up (MIT-2369) and meets the barrier | `_restore_turn` / the barrier | traced, not tested |
  | Journaled WebUI follow-up replayed after a restart | Its own, from the journaled metadata (a grant or `read_only` key is kept) | the barrier if a turn runs, else `_restore_turn` | RR: held then replayed; joined then replayed |

- **A restricted ephemeral turn with a pending queue does not exist today.** Step 3 keeps an ephemeral turn's
  authority on the turn. If such a turn were restricted by its message's grant in a session with nothing stored,
  a message for it with no grant (its own subagent's result, say) would resolve unrestricted, be held, and later
  run wider than the turn. Before step 4 it would have joined and stayed restricted. It cannot happen now: an
  ephemeral turn has a pending queue only in a Temporary Chat (`process_direct(ephemeral=True)`, used by dream, has
  none). A Temporary Chat message never carries a grant: the WebUI builds its metadata on the server and the channel
  entry point drops the keys. And the only senders of a grant or `read_only` key (the Work hub, Work REST create,
  the cron Work runner) run in their own `work:` and `cron:` sessions, never in a Temporary Chat's key. A Temporary
  Chat also cannot spawn (`spawn` is disabled there). Pinned by
  `test_a_temporary_chat_turn_never_carries_a_grant_or_spawns` and `test_the_grant_senders_use_their_own_session_keys`.
  Step 9, which turns the minting sites into grants, must keep this true or store the ephemeral turn's authority
  where the held message's admission sees it.
- **A message whose authority refuses** (its skill went away, or its grant names another skill) waits like any
  held message; its own turn delivers the refusal. Messages before it in the same snapshot still join.
- **The running turn keeps its admitted authority to its end.** A narrowing that another writer stores while the
  turn runs holds back the messages that arrive after it; it does not change the running turn's tool list (that
  is what the barrier avoids). The turn's own save merges the narrower value (step 3).
- **Equal joins.** A message with no grant in a scoped session, or with a grant that leaves the authority as it
  is, joins: the barrier rarely triggers within one session.

Settled while building step 5 (recovery and ask_user):

- **One rule.** Every turn that resumes is a turn of its own, so `_admit_turn_authority` resolves it from the
  stored value at resume time (refreshed from the file) and nothing the original turn carried. What that
  guarantees is admission and registry enforcement: the tools offered by name and every call the registry
  executes. The provider's final tool list (hosted and provider-added tools) is step 6; until then "never wider"
  does not cover it (see "Left for later steps" below). No stored record changed format: the inbox, the ask
  ledger, the recovery record, the checkpoint sidecar and the Work store are as before.
- **Two product changes, from the step 5 review.** A refusal is stored before its input is released ("Refusal
  durability" below), and a refused answer to a parked Work question leaves the task waiting on it. Both touch
  only the refusal path; an unrestricted turn never reaches it.
- **What the tests are.** RR is `tests/channels/test_restart_inbox_redelivery.py`. Its restarts are simulations in
  one interpreter, not killed OS processes: a "process" is a set of real objects (agent loop, session manager,
  recovery coordinator, WebSocket channel and inbox store, optionally the WebUI turn coordinator) over one
  workspace, and a "kill" drops them without any shutdown path while their tasks stay suspended in the event
  loop; the next "process" is built over the same directories and starts up in gateway order. The harness never
  runs the WebSocket outbound consumer: "delivered" means the reply reached the in-memory outbound queue, read by
  draining it. A crash that loses that queue is simulated by not draining it. The WebUI turn coordinator's
  background work is closed, not scheduled. So these tests show what the runtime decides and what reaches disk,
  not what a client finally renders.
- **Paths, and what covers them.** "Traced" means read in the source, not tested for authority.

  | Path | Authority, where | Stored value changed before the resume | Covered by |
  |---|---|---|---|
  | Recovery Continue (`handle_action` → `_queue_continuation`) | The stored value; admission in `_restore_turn` | Narrowed: runs narrower; a call the model still makes to a tool the value leaves out is denied by the registry and never executes. Refusing: the refusal is queued, no model request; the turn ends `failed`, so `turn_completed` puts the recovery back to `awaiting_user` with the same id and receipts. A restart offers it again and runs nothing; Continue refuses again; Dismiss resolves it and closes the receipts | RR: Continue after a narrowing; the narrowed Continue whose model calls the write tool (denied, never executed); refused Continue over a restart, then Dismiss |
  | Read-only auto-continue at start (`_read_only_resumable`) | Same | The skill narrowed: runs narrower. The skill deleted: the refusal is queued at start, then `awaiting_user`; the next start queues nothing | RR: auto-continue narrowed; refused auto-continue over two starts |
  | The session record written by another writer while the process was down | The in-flight checkpoint is distrusted (the record is newer than the sidecar), so recovery waits for the user (`restart_requires_confirmation`) and never runs by itself; a Continue runs under the new value | | RR |
  | A crash after a refused Continue was delivered, before the recovery went back to `awaiting_user` | The loop guard: a `resuming` record whose transcript did not grow goes to `awaiting_user` (`loop_guard`) at the next start, receipts kept, nothing re-run | | RR |
  | Parked `ask_user` answer | Its own turn's admission; `_build_turn` raises a refusal before `_accept_ask_user_answer` | Narrowed: the resumed turn runs narrower. Refusing: the answer is not stored as the answer (the reply and the refusal are kept as command rows the model never reads), the question stays parked (also after a restart); the reply's receipt closes. A later reply answers it once the stored value admits again, and the model never sees the refused one | RR: refused answer, restart, the skill back with a narrower list, answered |
  | Parked question of a Work task, answered through the Work hub (WebSocket) or Work REST | Same | Refusing: the task stays `waiting` with its question (`result_summary`); the refusal is its `error` and is on the `status.changed` event. Both transports still accept messages, and a later accepted answer resumes and finishes the task. A refused Work turn that is not an answer still fails the task. The refusal stays in `error` after a later success: no success path clears `error`, and clearing it there would change every Work turn's status event | RR: refused answer then accepted answer, through each transport; TA: refused Work turn fails its row |
  | Inbox redelivery after a crash (MIT-2406) | A held copy is dropped before admission; a real one is its own turn | A refusal's save records the receipt finished, as an answered turn's does: a crash after it drops the redelivery; a crash before it redelivers the message, which is refused again | RR: crash between refusal and receipt close; step 3 RR tests |
  | Journaled follow-up replay | Step 4 (barrier, then its own admission) | | step 4 RR tests |
  | Sustained-goal continuation slice (`maybe_continue_turn`) | Its own turn's admission; the slice copies the message metadata, so a grant is applied again (it only narrows) | Narrowed: the slice runs narrower. Refusing: the refusal, and no further slice is queued; the goal stays in the session for the user | traced, not tested |
  | Within-turn goal continuation (`continuation_callback`) | The running turn's authority (step 4: a turn keeps its admitted authority to its end) | | traced, not tested |
  | Checkpoint materialized at resume (`restore_runtime_checkpoint`) | Pending calls are never executed; they become interrupted results and the model decides again under the resumed turn's authority, which the registry enforces at execution | | traced (registry: step 2 tests) |
  | Provider conversation state resumed | The request's tool list is the resumed turn's (filtered by the registry, step 6 for the provider list) | | traced, not tested |
  | Subagents running at the crash | Not resumed after a restart | | traced |
  | A child that finished before the crash, its result not yet consumed by the parent (or held by the barrier after a narrowing) | The result is only on the in-memory bus; it has no durable record, so a restart loses it. Not an authority question; step 8 (below) | | traced |

- **A refused auto-continue tells the user at start.** At start the refusal sentence for the interrupted request is
  queued without the user having asked again: it says why the request will not finish. The recovery then waits
  for the user; a later start queues nothing more for it.
- **A refused answer is not stored as the answer.** Its rows are command rows, outside the history the model and
  the ask ledger read; the question stays parked and the next accepted reply answers it.
- **Refusal durability.** The refusal is kept the way `_dispatch_command` keeps a command reply: the input and the
  refusal sentence as `_command` rows, which history replay shows and the model never reads. One fsynced save
  (`_record_authority_refusal`) carries those rows, the journal acknowledgement of a journaled follow-up, and the
  inbox receipt's entry in the finished list, before the reply is put on the outbound queue and before the
  dispatcher closes the receipt. This is the same durable point an ordinary final reply has (its history row in
  an fsynced save before the receipt closes); the live copy on the outbound queue is volatile for both. What is
  guaranteed, for a user message refused on the turn path:
  - a crash before the save leaves the input's durable record (inbox receipt or journal entry): it is redelivered
    or replayed at the next start and refused again. A message with neither (no `client_message_id`, or a
    channel without an inbox) is lost with its input, as an ordinary message would be;
  - a crash after the save leaves the refusal in session history, and the redelivered receipt is dropped as
    finished;
  - so the refusal is recorded at least once for every input that had a durable record, and recorded more than
    once only if a crash lands before the save, once per such crash: bounded by acknowledgement, not by a fixed
    count. The wire copy is sent at most once per attempt; a client that lost it sees the refusal where it sees
    any reply whose live copy was lost.
  Not covered by this: a refused command beside a running turn (`_dispatch_command_inline`) is published without
  a history row, as any inline command reply is; a refused recovery Continue or auto-continue keeps the recovery
  record (`awaiting_user`, receipts open) as its durable record and adds no row; a refused system-channel turn
  (a subagent result, a session message) adds no row (step 8 for subagent results); a refused ephemeral turn
  writes nothing (`process_direct(ephemeral=True)` gets the persistent session object for a stored key, so the
  check is on the turn, not left to `SessionManager.save`, which already skips non-persistent sessions such as
  a Temporary Chat; a refusal cannot reach a Temporary Chat anyway, see step 4); a message with no text and no
  media (a WebUI follow-up carrying only attachment cards) has no user row to store, so its refusal is only
  queued, and its journal entry is acknowledged in the same save. Only the turn's own message has a receipt to
  record: the refusal is raised before the runner can inject a follow-up. Covered by RR: crash after
  the receipt closed, before the outbound queue was consumed; crash while the refusal of a journaled follow-up
  was being queued (the journal entry used to be gone by then); a refused message without a receipt; crash
  between the save and the receipt close; a refused cards-only follow-up leaves the journal. TA
  (`tests/agent/test_turn_admission.py`): a refused ephemeral turn on a new key and on a stored key writes
  nothing.

Left for later steps, found while reviewing step 5:

- **Provider-added and hosted tools (step 6).** A resumed request filtered to a narrow list by admission and the
  registry still gets the provider's own tools: the Responses builder appends default hosted tools and merges
  `extra_body` after the function list (`nanobot/providers/openai_compat_provider.py`,
  `_build_responses_body`, about line 1546), and Codex replaces the list with `extra_body`
  (`nanobot/providers/openai_codex_provider.py`, about line 140). Hosted execution never passes the local
  registry. Step 5's guarantee is admission and registry enforcement; the final provider list is step 6.
- **Idle compaction at start, and SDK compaction (step 7).** The startup idle sweep schedules archival
  (`nanobot/agent/autocompact.py`, about line 150) and `Consolidator.compact_idle_session` reloads the session and
  calls `archive_session`, which sends a model request (`nanobot/agent/memory.py`, about lines 1746 and 1379),
  without resolving the session's authority, so a refusing session is still summarized. The SDK reaches the same
  call directly (`nanobot/sdk/clients.py`, about lines 215 and 225).
- **A refused heartbeat's refusal goes to the evaluator (step 7).** `process_direct` refuses a blocked heartbeat
  session, but the refusal text is non-empty, so the caller passes it to `evaluate_response`
  (`nanobot/cli/gateway_runtime.py`, about line 927), which sends a model request without authority
  (`nanobot/utils/evaluator.py`, about line 99) and can decide not to deliver the refusal.
- **A finished child's result lives only on the bus (step 8).** A child that finished publishes its result to
  the in-memory bus (`nanobot/agent/subagent.py`, about line 648); the follow-up journal takes only the
  `websocket` channel (`record_pending_followup`, `nanobot/session/recovery.py`, about line 247), and the
  result is persisted only once the parent admits it (`_persist_subagent_followup` in `nanobot/agent/loop.py`).
  A crash before that loses it; the join barrier, which holds the result after a narrowing, makes that window
  longer.
