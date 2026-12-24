# Sera's twice-daily review

All three steps are built: the activity record (`activity.py`), the computed
report (`review.py`) and the model's text (`review_text.py`).

## In short

Twice a day, Sera gets a report on how she played: XP an hour by farm, deaths,
time lost and why. **Code computes every figure and finds every problem. A
larger model only explains them and suggests what to look at.** The owner reads
the report on the dashboard. Nothing in it changes what she does.

It comes in three steps, each useful without the next:

1. **Record:** a small activity record, and a snapshot each time she gets stuck.
2. **Report:** the computed report, with no model.
3. **Explain:** the model's text and suggestions on top.

## Why

Two things exist already and stay as they are: the daily digest (`leads.py`) and
her journal (`journals.py`) say what she knows of the world, and
`self_improvement.py` tightens a farm spot's margins after a death or an
emergency recall. Neither says how a day went.

Watching her by hand for a day found long stalls that no alarm reported: held on
one square by an attacker she could not see, stepping between two squares,
walking in circles before a map, and a third of the time spent off the farm on
errands. The alarms wait 20 minutes, and small changes reset them: any step or XP
for the "stuck" alert, any change of XP, health, mana or map for the farm stall
watch.

What she kept could not show it either. Her decisions are kept for 30 days
(`decision_log`), but steps, shots, time and what was in view are not, and model
counters are lost at a restart.

## Step 1: the record

`activity.ActivityRecorder` watches her tasks. Each hook catches its own errors
and does little more than a few comparisons and an append in memory:

- **Each engine step:** `TaskEngine._step`, after the check that holds the engine
  still. While it is held there are no looks, so that time is a gap, and what the
  other hooks see meanwhile is dropped.
- **Steps and squares:** `client._note_position`.
- **Actions:** `client.record_action`.
- **Blows:** `client._handle_drawinfo`, which sorts each line once and keeps only
  the time.
- **Deaths:** `client._record_post_mortem`.

It only reads her tasks' state. Some questions change the task that is asked
(`FarmTask.pull_rest_due` ends a rest that is over), so it never asks those.

### Samples (`activity`)

One row every 30 seconds while she is playing, and one when her activity or
map changes (at most one every 5 seconds):

| Column | Meaning |
| --- | --- |
| `at`, `seconds` | When the row ends, and how long it stands for |
| `run`, `version` | This process's start, and the bot's version |
| `activity` | One of: farm, respawn-wait, rest, waiting, town, quest, explore, reading, errand, recovery, travel, go-here, stopped, other |
| `subject` | The farm spot, quest or trip |
| `map`, `x`, `y` | Where |
| `exp`, `level`, `hp`, `sp` | Her figures at the end |
| `moved`, `squares` | Steps taken, and different squares stood on |
| `actions_json` | The ten most frequent actions, with counts |

- **Activity** comes from the running task, its child, the autoplay phase and,
  inside the farm circuit, the running service or wait (`activity.doing`). The
  phase alone is wrong: after a failed farm it stays "adaptive-farming" with no
  child while she waits to try again. That is `waiting`, but `recovery` while an
  emergency recall that ended her trip has yet to land. A test covers every
  phase, so a new one can't silently count as "other".
- **Errands and travel of a farm** carry the farm's name as their subject, so a
  farm can be judged with what it costs around it.
- **A short stay** (under 5 seconds) counts in the row of what took longer.
- **Disconnected time** leaves no rows, and neither does a pause of over 10
  seconds between two looks. The wait after a failed engine step (up to a minute)
  does count: she stands still.
- **Kept** 7 days, and at most 40,000 rows.

### Events (`activity_events`)

| Event | Holds |
| --- | --- |
| `trip` | Kind, label, start, seconds played on it, result (done, failed or interrupted) and why, stops made, money gained or spent, its most frequent actions |
| `recall` | Place, how, and whether only raised margins called it |
| `death` | Place, cause, what she was doing, XP before and after |
| `farm-choice` | The farm picked, the one before, and what was held back at that moment with the reason |
| `models` | All model users' counters since the start in one row, every 10 minutes and at a clean stop |

A trip is one of autoplay's outings (quest, key, explore), or a farm circuit's
stretch of errands (`town`, with the errands' names). The recorder looks at what
is under way, not at the places in the code that end a trip. So every end is
seen: an outcome, another phase taking over, a disconnect or a Stop.

- **Errands** less than 30 seconds apart are one stretch. The walk back to the farm
  after the last one is not part of it: samples count that as travel.
- **Money** is read once her bags and bank balance are known, so a quest's reward
  counts although it shows only after a reconnect. It stays empty if they are not
  known within 2 minutes. A stretch of errands counts up to its last one.
- **A connection lost in a dangerous fight** can end a trip as "interrupted" with
  no reason. The death or recall beside it tells the rest.

Kept 30 days, at most 20,000 rows. Counters start at zero with each run, so a
report adds up differences within a run.

### Stall scenes (`stall_scenes`)

A scene is saved when one of these rules holds, looked at every 5 seconds:

| Rule | Fires when |
| --- | --- |
| `held` | Within 3 squares for 2 minutes, no XP, and at least 3 blows (hit, missed or blocked) from something not in view |
| `pacing` | At least 40 steps on at most 4 squares within 3 minutes, no XP. It goes on down to 30 steps |
| `circling` | Entered the same map 4 times in 15 minutes, the first and last at least 3 minutes apart, no XP and the same goal |
| `idle` | Within 3 squares for 3 minutes, no XP, and no wait that explains it |

A stated wait never fires `idle`: a respawn, a rest, a savebed blocker she
already reports, or a Stop. One that begins later ends the scene. The others still apply
during a wait. Poison, disease and map hazards also print "hit you" and are no
blows. An arrow or spell is named for itself, not for who sent it, so it counts
only when no hostile is in view.

`idle` was set by replaying about ten hours of samples taken every 20 seconds,
beside a person's list of stalls. Three minutes found every listed one that the
samples show standing still that long, and two nobody had listed; five minutes
missed three. Listed stalls under three minutes are not found by `idle`.
`circling` found the one long walk in circles. `held` and `pacing` could not be
tested that way: such samples hold no messages and too few steps. Their numbers
are first guesses, to be checked against the first days of real scenes.

A scene holds the rule, its times, the map and square, her tasks and figures, and
the creatures in view. It also holds what the rule's whole window saw: counts per
action (steps and shots too), a trail of her squares and the last 40 messages. It
is written when the rule fires, and its end and reason are added when she gets
away. The same rule on the same map within 30 minutes adds to the count and time
of the first scene. Her decisions are not copied: those between `at` and shortly
after `ended` are in `decision_log`.

- **Privacy:** messages come through `messages_since`, which leaves out player
  chat but not a player's name in an ordinary server line. So every text of the
  record is also screened with her private terms before it is stored. Other
  players in view are only counted. A stranger's name in a server line can still
  get through, so the record stays private.
- **Size:** at most 48 KB each, the newest 100 kept for up to 30 days, at most 12
  an hour.

### Storage

**The game's loop never writes.** A daemon thread reads her private terms from
the loop, screens the rows and writes them every 60 seconds. If the database is
locked or full, or the terms can't be read, the rows wait for the next time: up
to 200, deaths and recalls kept first, then scenes. A crash loses about a minute,
and the end of a trip or scene that was under way. So does a clean stop at which
her private terms can't be read: nothing is stored unscreened.

`BotMemory.activity_rows` reads the tables back. Only a review may use it; the
page and the chat read a single stall through `stall_scene`.

## Step 2: the report

`review.build` turns the rows into one report and does nothing else: rows in,
report out. `review.Reviewer` runs it on its own daemon thread, so a slow model
call in step 3 never holds up the recorder's writes.

- **When:** 00:00 and 12:00 UTC, and four minutes for the record's last rows to be
  written. Constants, not settings.
- **What it covers:** the 12 hours before. After a missed time (a restart, she
  was stopped) it writes the latest due report at the next start, not every one
  she missed.
- **The first one** starts where the record began, so the time before is not
  counted as offline.
- **Too little data:** under 2 hours of play leaves out the rates and
  comparisons and says why. Offline time, deaths and stalls are always reported,
  so an 11-hour outage can't hide.

### The figures

- **Time:** hours played, stopped, and with no rows ("off or held"), and the
  share of each activity. No rows means that she was off, disconnected or held
  still by an operator. The report can't tell which, because it never reads
  operator-assist state.
- **XP:** gained, and an hour, over all played time.
- **By farm:** time, XP, XP an hour on the farm, and XP an hour with its errands
  and travel counted. The second one is what a farm is really worth. A farm she
  was on for under 10 minutes has no rate: one lucky minute reads as millions.
- **Trips** that ended in the window: count and minutes by kind (only
  the part inside it), and how many did nothing (no stops, no
  money gained or spent, or failed).
- **Deaths and emergency recalls:** place, cause, minutes and XP lost.
- **Stalls:** count and minutes by rule.
- **Models:** requests, errors and no answers for each model user, where it
  counts them.
- **Before and after:** her XP an hour against the report before on the page; the
  main figures of the two reports before are in the report.
- **Version changes:** if she was updated in the window, the main figures before
  and after, with the hours behind each. No verdict under 3 hours a side.

Stall scenes can overlap (standing still during a walk in circles), so their
minutes are joined, not added. A repeated stall that still runs when the report
is written is told as "at least": its row does not say how long this time lasted.

XP is the sum of its gains between rows of one run. A loss at a death is shown
apart, so it can't hide in a rate.

### Findings

Rules turn figures into findings. Each has an id, a fixed code, a severity, its
figures and, where single rows show it, the ids of its evidence (scenes, deaths
or trips). Starting set:

| Code | Rule |
| --- | --- |
| `stall` | A scene of 2 minutes or more, or 10 minutes in total for one rule and map |
| `errand-share` | Over 25% of farming hours spent off the farm |
| `empty-trips` | Half or more of at least 3 trips of one kind did nothing |
| `poor-farm` | 30 minutes or more, errands counted, on a farm worth under half of another used in the same window, which the farm choice did not list as held back |
| `repeat-death` | 2 deaths on one map or from one cause |
| `xp-drop` | XP an hour down 40% or more on both earlier reports |
| `offline` | Over 15 minutes with no rows |
| `model-errors` | Over 20% of one model user's requests failed, of at least 10 |

The ten that cost the most time are kept, and the number left out is given. A
report with none says so. A finding's minutes are what it cost, so far as the
rows can say: for a poor farm or an XP drop, the time the better rate would
have saved.

**Did it get better?** Code also looks up each finding of the last report by
code and subject, and marks it *gone*, *still there* or *can't tell* (she did
not go there, or play long enough). This judges the suggestions by outcome, not
by a second model.

## Step 3: the model's text

`review_text.Explainer` asks once for each report, on the reviewer's thread.

### What the model gets and gives

It gets the report as plain lines (`notes`): the figures, the findings and, for
the three costliest stalls, a summary made by code (rule, place, creatures, most
frequent actions, how it ended). The findings come first, since the end is what
is cut. It never gets raw messages, chat or journal pages.

It answers with JSON only:

- **`readings`:** for a finding id, one or two sentences on what it may mean.
- **`suggestions`:** at most 3. Each names up to 3 finding ids and says what to look
  at or try. Code adds the figure of the next report that would show that it
  worked (`MEASURES`): in trials the model picked some that did not fit.
- **`summary`:** how the half-day went, at most 120 words.

### Checks on the answer

- A reading or suggestion with an unknown finding id is dropped.
- **No figures from the model.** A sentence with a number is dropped, in digits
  or in the usual words ("nine minutes", "half her time", "an hour", "once"). A word
  list can't be complete, and a plain "one" stays ("the one farm"). A figure within
  a name of the report (a farm called "ruins 0303") is none. The page prints each
  finding's figures beside the text.
- `journals.grounded` drops sentences with a name the report doesn't hold.
- If no usable summary is left, the report stays as computed.

These checks can't catch a wrong cause in plain words. So the page labels the
text "a model's reading, not checked", and always shows the evidence. In the
days before this design every real cause was found in the code, so expect
hints, not diagnoses. In trials on real samples the readings mostly said the
finding again in other words.

### Which model

- **`large`, through the chat's endpoint and key,** as the journal's place pages
  use now. No new endpoint, key, flag or gateway change. Without a chat model
  the reports have no text.
- **It fits an 8k context.** At most 6,000 characters in and 4,096 tokens
  out, with the prompt.
- **It yields.** The chat's key serves one request at a time. So the journal's
  large pages, the daily digest and the review share one slot
  (`local_model.LargeSlot`). None of them starts while the owner chats or for 5
  minutes after, and the chat waits for the one that runs, 90 s at most.
- **If it fails** it tries again each hour until the next report. After three
  answers of no use it leaves that report alone. The computed report is already
  on the page and doesn't wait.

## Where the owner sees it

- **The dashboard's Mind page** gets a "How she did" card after "Decisions": the
  latest report, with older ones to page through. Findings come first, each with
  its figures, its evidence and the model's reading. It is read-only, by the owner
  decision that Start, Stop and Go here are the only controls.
- **`GET /api/reviews`** gives the newest report, `?limit=N` more of them,
  `&before=ID` those before one, and `?scene=ID` one stall scene.
- **The Sera chat and MCP** get one read tool, `get_reviews`, screened with
  her private names like the others. It leaves out the model's text: that
  would push findings out of a short answer, and a reader there can look at
  the evidence. An agent session can start from a finding and its scene.
- **Operator help:** the page marks the report as the dashboard marks her
  progress today. The recorder never reads operator-assist state, which her
  rules forbid, and that mark is for all time, not one report.
- **No message is sent** to a phone, email or chat.

Reports go in a `reviews` table: the figures and the findings, and the text
with the model that wrote it. The newest 120 are kept, about two months.

## What it must never do

These rules are also in `AGENTS.md`:

- Nothing that decides what she does reads `activity`, `activity_events`,
  `stall_scenes` or `reviews`.
- The review files no feedback, and the feedback filer and its producers never
  read these tables: their issues are public, and these are private.
- A suggestion is text for the owner. It never becomes a setting, a hint, a
  tactic or a task by itself.
- Safety limits, heal and flee lines, routes, spending and every figure stay in
  code.
