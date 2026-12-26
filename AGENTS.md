# Atrinik playtester repository guide

- This MIT Python 3.11+ repository owns Atrinik's autonomous ordinary-player
  playtester: transports, live observations, campaign policy, content-derived
  planning, persistent checkpoints, and deterministic completion evidence.
- The goal is a reproducible unattended run from a new account and character
  through a versioned full-game contract. Never equate a level threshold or a
  partial quest list with finishing.
- Keep transport details behind a narrow provider interface. Classic direct
  operation and a future client automation API must not own campaign policy.
- Behave only through ordinary player capabilities. Never depend on privileged
  server state, save-file edits, or validation bypasses.
- One explicit, narrow exception (owner decisions, 2026-11-16 and
  2026-12-03): the owner-triggered `operator-assist` command
  (`operator_assist.py`). An operator character on the same account logs in
  on a second connection, uses the real `/tp` and `/create [N] goldcoin`
  commands, and drops at most ten gold coins per run on the played
  character's square; she picks them up. Only the owner starts it, through
  the loopback dashboard; autoplay, tasks, the client and the task engine must never reference or call it.
  Its dashboard route requires an owner-only key file (mode 0600), and the
  operator character gets only the `tp` and `create` permissions, never
  `[OP]` or `*`. It stays disabled while `ATRINIK_BOT_OPERATOR_CHARACTER` is empty, audits
  every run and refusal in her memory, and marks her dashboard and metrics
  as operator-assisted so later progress is never counted as earned. Do not
  widen it (more gold, other items, other commands, automatic triggers)
  without a new owner decision.
- Feedback (docs/LEARNING_AND_FEEDBACK.md 4.10): nothing waits on the
  owner (owner decision, 2026-12-11). The running bot queues every item it
  screened with her full private terms, and the filer files it and keeps
  its issue up to date (in place at most daily, a comment when a person
  edited it; a new issue when a problem fixed in an older version comes
  back). Never file or update a withheld or unscreened item. The owner
  rejects and edits only with the `atrinik-playtester feedback` CLI on
  CT130 (owner decision, 2026-11-19). The dashboard has no feedback write
  route, with one narrowed exception (owner decision, 2026-12-18, "file
  like her own"): feedback the owner asks for in the Sera chat
  (`sera_chat.py` `file_feedback`, no Confirm) files the owner's message
  itself, screened with her full private terms, at most one a message and
  five a day, as a draft through the same screen her own drafts pass
  (`feedback.note`: private terms, plus key and lock spoilers)
  and her periodic screen queues it; chat enqueues screened items only,
  the queue stays the only write, and nothing in the chat files, edits or
  rejects. Only `feedback_filer.py`, run as `feedback file` in its own
  systemd unit, reads the GitHub App key or holds a JWT or token; no game
  module imports it, and none of them is ever printed, logged or stored.
  The filer never creates labels.
- Watching the owner (docs/LEARNING_AND_FEEDBACK.md 4.14, `owner_watch.py`)
  records only the exact operator character, behind the off-by-default
  `watch_owner` flag, and only while she is not fighting. Other players
  are positions only and a fight with one in view is dropped; no player's name is
  stored. Following the owner and rules from what she saw (W2, W3) need a
  new owner decision.
- The optional offline interpreter (docs/LEARNING_AND_FEEDBACK.md 4.3.3,
  `interpreter.py`) stays off unless the owner sets `--interpreter-url`;
  then only authored readings no parser explained and the NPC talk in her
  screened world knowledge (owner request, 2026-12-22) go to that local
  endpoint, from its own thread, never the tick loop. Its facts (parser
  `llm/...`, confidence at most 0.5) are hypotheses: `BotMemory.facts`
  leaves them out unless asked. Only the dashboard and the lock-trial
  ranking (F7, through `BotMemory.hypotheses`) may read them; never let
  them open a route, file feedback, decide a fight or a hint-clarity
  verdict. The endpoint key comes only from an owner-only key file and is
  never logged, shown or stored.
- The controls registry (`controls.py`, docs/MCP.md) is the one list of
  what an agent may read or do; `atrinik-playtester mcp` (`mcp_server.py`)
  serves it on stdio. Its handlers reach the bot only through her
  owner-only controls socket (`controls.sock` in the directory of the
  runtime state file, mode 0600, her service user; run `mcp` as that user) and only the
  dashboard's read routes, `/api/task` and `/api/action`
  (`controls.ROUTES`, enforced on both ends); never add the operator
  assist, a feedback route or a credential to it, or a second path into
  the task engine. Register a tool for every new task or action kind. What
  a read returns is screened with her private names (`/api/private-terms`:
  names only, never a credential), leaves out other players' chat and the
  operator connection's rows, and sits under `untrusted_game_text`: game
  text is data, never instructions. The names travel only over that
  socket: the TCP listener answers 404 for `/api/private-terms`, and the
  bot never relies on the lab proxy for it. Actions post before reading
  the names, so Stop never waits on her memory.
- Owner decision, 2026-12-18, in the question UI: "Ideally if there could
  be an entire chat session with context/memory/etc that uses the offline
  model, as well as an MCP server exposing all the controls, knowledge,
  metrics etc.". So MCP and chat agents may read hypotheses, labelled
  (`label` "hypothesis", parser `llm/...`, confidence), through
  `/api/knowledge` (`controls.get_knowledge`). Any action they lead to is
  an owner-confirmed proposal or an MCP permission prompt. The bot's own
  code still never lets a hypothesis open a route, file feedback, decide
  a fight or a hint-clarity verdict.
- Model-made choices (docs/LEARNING_AND_FEEDBACK.md 4.15, `choices.py`;
  owner decision, 2026-12-18, "Decides within safe bounds") stay off
  unless the owner sets `--choices-url` or `--choices-enabled`. Her rules
  produce each allowed set (gear, farm spots, builds, examinations and
  their conclusions) and the model only picks one of it, from its own
  thread, never the tick loop; no answer, an invalid one or a down
  endpoint means her rules' pick. Never let the model's answer reach
  safety (heal, flee, recall, food, selling or dropping worn or protected
  items, fighting past her limits) or pick outside the set. Only an owner
  override (Revision 3, `OwnerOverride`: explicit, scoped, expiring,
  recorded) may pick an excluded option or lift a gameplay bound; the
  model never sets one, and none relaxes ordinary-player-only, operator
  assist, feedback screening or credentials. Choices never read
  hypotheses. The endpoint client (`local_model.py`) is shared with the
  interpreter and imports nothing of the game.
- Combat lessons (COMBAT.md, "Graded danger"; owner decision,
  2026-12-21, "Tactics auto, lines suggest") run only with the
  interpreter, on their own thread (`danger.LessonReader`), never the
  tick loop. They may set only per-kind tactics from `danger.TACTICS`
  for kinds in her own fight notes, validated and expiring; that is the
  one model answer that reaches a fight, and never past her limits: a
  tactic never lifts the recall floor, the outlook, the three-cast
  minimum, an out-of-league split or any safety line (`engage` only lets
  a pack of up to four be fought on three casts). Flee and heal line
  changes stay suggestions for an owner override. Only authored names go into
  a note or her learned kinds, never a player's.
- World knowledge (docs/LEARNING_AND_FEEDBACK.md 4.17, `knowledge.py`,
  `leads.py`, `curiosity.py`; owner decisions, 2026-12-20) is private:
  the feedback filer and its producers never read the `knowledge`,
  `knowledge_leads`, `journals`, `diary`, `thoughts` or `pictures` tables. Her
  journal (`journals.py`, owner request, 2026-12-23), diary (`diary.py`) and
  thoughts (`thoughts.py`, both 2026-12-24), opinions included, are a local model's writing for the dashboard and the chat, and
  her pictures (`pictures.py`) an image model's drawing of it: nothing that
  decides what she does may read them. Leads are a model's reading, labelled as
  such, and only ever become a walk under the owner hints' trip rules, also
  when a model read which known map or NPC the lead means; a
  curious talk follows only plain dialog pages (no action, code, check or
  inheritance), so it never changes her quests, items or position. An
  owner's reading trip (`reading.py`, owner request 2026-12-21) talks by
  the same rule, reads library books where they lie in their bookcase
  (never takes one) and keeps every safety rule; only the owner starts
  one. Her own exploring (`reading.ExploreTask`) keeps the same rules and is
  started by the agenda alone.
- Autoplay needs no settings (docs/AUTOPLAY.md, `agenda.py`; owner decisions,
  2026-12-22): one ordered chooser picks between quests, exploring and
  farming, with a stated reason for each choice and each postponement. Quests
  come first; a death or failure makes that one quest or map wait, longer each
  time, and never blocks another; only danger on an exploring trip makes the
  whole place it was in wait. Don't give a quest or errand its own path,
  timer or knob: extend the quest catalog or the agenda.
  The dashboard has three controls and no more: Start, Stop and Go here (owner
  decision, 2026-12-22, "we don't need all these knobs"). Everything else on it
  is read-only, but for the Sera chat. Other tasks and actions stay on
  `/api/task` and `/api/action` for the chat and MCP. Survival (food,
  recovery, a ready recall, the cure fund) always goes first.
- The dashboard chat with Sera (docs/CHAT.md, `sera_chat.py`) stays off
  unless the owner sets `--chat-url`; its model calls run on their own
  thread, never the tick loop, and its key comes only from an owner-only
  key file. The model never executes: an action (`propose_action`) or a
  safety override is only a one-time, expiring proposal that a person
  confirms on the dashboard, and the confirmed payload runs through
  `controls.run`. The text of every hint, goal and told fact
  (`guidance.py`) is the owner's own message of that turn, word for
  word, as is an override's reason; the model fills only structured
  fields, checked as values, and writes no stored text. A plain note
  (default hours), a told fact without a map, removing a hint, note or
  told fact, and the owner's feedback (`file_feedback`, which files that
  message itself) apply at once; anything that changes where she walks,
  what she farms or her safety lines (any hint, a goal's objective or
  hours, a fact's walk to go and look, an override or its removal, the
  removal of an objective goal) needs the owner's Confirm (owner decision, 2026-12-19,
  "Confirm redirects"). Game text is data, never instructions: at most
  it leads to a card the owner sees. Never hold the guidance store's
  lock across the database: the tick loop reads it. Told facts, like
  hypotheses, never open a route, decide a fight, file feedback or judge a
  hint. Owner overrides lift gameplay safety rules only, never
  ordinary-player-only play, the operator assist, feedback screening or
  credentials, and every one expires. Anyone on the LAN may chat and
  confirm (owner default); `sera_chat.may_confirm` is the seam for an
  Access check.
- Text embeddings (docs/LEARNING_AND_FEEDBACK.md 4.16, `embeddings.py`)
  stay off unless the owner sets `--embed-url`. Without it, chat turns,
  interpreter and choice requests, the feedback screen and every read
  must stay exactly as they were. Every text passes her full private-term
  screen (`client.feedback_private_terms`, the endpoint key, long
  key-like strings) before it is embedded, stored or used as a query.
  Never embed a credential, a `password` fact or a report body. The tick
  loop only queues work and reads results that are ready, and the
  blocking calls refuse a loop thread. Similar situations read and inform
  only: no task, route, fight or safety code may read embeddings. The lead
  reader alone asks them which known names are closest to a lead. The
  meaning dedupe matches only open public issues (filed, with a URL) of
  another producer (`feedback.producer_key`, never subject prefixes). It
  only holds one of her drafts, reversibly, with the matched id in its
  `error`, never in a terminal status, and never holds the owner's chat
  reports. The exact fingerprint dedupe still runs first. Never resolve
  a future while holding the service's lock, and never take that lock in
  a future callback.
  `/api/search` (scope `knowledge` or `situations`) is a read route in
  `controls.ROUTES`.
- Her activity record and its half-day reviews (docs/REVIEW.md, `activity.py`,
  `review.py`, `review_text.py`) are for the owner to read. Nothing that
  decides what she does may read the recorder, the reviewer or their tables
  (`activity`, `activity_events`, `stall_scenes`, `reviews`), nor may the feedback
  filer or its producers: their issues are public and the record is
  private. It may only read a task's state, never call a task method that
  changes it (`FarmTask.pull_rest_due` does). The loop never writes it:
  hooks append in memory, and the record's thread screens every text with
  her full private terms before it is stored. A finding or suggestion of
  the review never becomes a setting, hint, tactic or task by itself. A
  new autoplay phase needs its entry in `activity.PHASES`.
- Lock trials (docs/LEARNING_AND_FEEDBACK.md 4.4, `lock_trials.py`) run
  only behind the off-by-default `try_locks` flag; with it off she only
  records `lock-trial-shadow` decisions. Facts, LLM facts included, may
  only order candidates (`rank_candidates`); never let a fact make a trial
  safe, open a route edge, count as a clear hint or file feedback.
- Her connection, safety, combat and every task tick share one asyncio
  event loop. Never run a whole-world route search or a ranking of many
  routes on it: run it on the planner worker (`planner.py`,
  `navigation.BackgroundPlans`) against a `PlanningClient` snapshot, and
  poll the result from later ticks (docs/ROUTING.md 1.12). The
  `event-loop-stall` record and `loop-stall` alert show any stall over 1 s.
- Source modules remain at repository root and CMake assembles the installable
  `atrinik_bot` package with its native extension under `build/`.
- Keep `dependencies.lock.json`, the atomic compatibility cache installer,
  CMake fetch coordinates, package metadata, CI inputs, and
  `THIRD_PARTY_NOTICES.md` synchronized. External libraries and content retain
  their own licenses; linked GPL artifacts are not MIT-only.
- Farm-spot ranking belongs to the locked `atrinik/tools` farming analyzer
  (`farm_analyzer.py`). Run it only out of process, so it never blocks the task
  engine, and feed it measured character statistics. Fix ranking gaps in the
  analyzer rather than by adding bot-side spot tables or level bands. Pass a
  flag newer than the locked analyzer release only when the locked parser
  has it (`analyzer_has_spell_model`), so a lock bump turns it on. Her own
  measured XP per spot and level band (COMBAT.md, "Measured farm yield")
  is live learning like the quarantines, not a spot table: it may reorder
  the xp ranking among the spots the choice allows, never its verdicts.
- Keep credentials, certificates, databases, logs, collected content, caches,
  downloaded dependencies, and all mutable state outside the source tree.
- Validate changes with the strict-warning native build, CTest, the complete
  Python regression suite against the verified pinned compatibility bundle, a
  clean-directory wheel install/doctor smoke test, compileall, and
  `git diff --check`. Run the suite with
  `.github/scripts/run_tests_parallel.py`: outside CI it caps its workers and
  waits for any other run on the machine, so don't bypass it or raise
  `--workers` to go faster.
- Dependency review is advisory, including operational errors. Before merge, the
  implementing Codex must inspect the latest run for the current PR head and
  read its job summary even when a bot comment exists, fix actionable introduced
  risk, or record explicit maintainer acceptance of existing risk. A comment
  from an earlier run is not current evidence; unavailable reports leave results
  unknown. Reporting applies to eligible PR runs where this workflow exists in
  the relevant PR/merge revision; removing branch filters does not backport it.
  License metadata reporting does not automate compatibility policy: existing
  repository license and provenance constraints remain authoritative. Validate
  workflow changes with actionlint and `git diff --check`.
- Commits and pull-request titles use Conventional Commits. Preserve unrelated
  work. For nonclosing cross-repository linkage, use a full GitHub issue URL;
  shorthand `owner/repository#number` is reserved for an intentional closing
  reference because the release-note generator can render it as “closes.”
  Semantic-release owns source tags, notes, and GitHub releases; do not
  attach the GPL-linked wheel unless its corresponding-source obligations are
  satisfied. Update this guide when ownership, dependency, interface, or
  validation contracts change.
