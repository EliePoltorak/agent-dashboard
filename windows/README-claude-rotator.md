# claude-rotator — multi-account switching for Claude Code

Switches the **Claude Code CLI** (terminal, VS Code, and app-spawned sessions) between
your Anthropic accounts by swapping a **long-lived setup-token**. All accounts share
**one** `~/.claude` config — same skills, MCP connectors, and session history — and only
the auth token changes.

- **Script:** `claude-cli-account.ps1` in your rotator folder (wherever you put this repo's `windows/` files).
- **Invoke via** the `claude-rotator` (or `claude-cli-account`) PowerShell profile function.

## Quick start

**You need:** Windows 10 or 11; [PowerShell 7.5 or later](https://aka.ms/powershell) (`pwsh`); Python 3.10+ with the `py` launcher;
the Claude Code CLI (`claude`); Git, only for updates. Optional, each for its own tab or feature: the Claude desktop app,
the Codex CLI, the Grok CLI, the Antigravity app (Gemini), Kimi Code (the `kimi` CLI).

1. **Get the files.** Clone this repo. The folder you run from (the **rotator folder**) is the repo's `windows/` folder,
   or a copy of it anywhere you like. Run from the clone itself, updates come from `git pull`: `rotator-sync` is for a
   separate copy: inside the clone `--pull` is refused and `--check` reports no drift.
2. **Load the shortcuts.** Add one line to your PowerShell profile (`notepad $PROFILE`), then open a new terminal:
   ```
   . "C:\path\to\rotator-folder\rotator-functions.ps1"
   ```
   That defines `claude-rotator`, `claude-account`, `claude-resume` and the `claude` wrapper.
3. **Settings (optional).** Copy `rotator.local.example.json` to `rotator.local.json` in the rotator folder. Every key is
   optional and is explained in the example file; `repoClone` (your clone) is what `rotator-sync` needs for updates.
4. **Add your accounts.** For each Claude account, sign in to it in a browser, run `claude setup-token`, and store the token
   under a label of your choice (`A`, `B`, ...): `claude-rotator --capture A`. Put the account's address in
   `%USERPROFILE%\.claude-cli-accounts\A\email.txt`. Details: *Add a new account / seat* below.
5. **First run.** `claude-rotator --status` probes every seat and shows its usage; `claude-rotator --switch best` switches to the
   seat with the most headroom (`--best` only ranks them).
6. **Automatic rotation (optional).** Register the 5-minute watcher (run once; adjust the path):
   ```
   $a = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument '"C:\path\to\rotator-folder\check-rotate-hidden.vbs"'
   $t = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)
   Register-ScheduledTask -TaskName 'Claude usage auto-rotate' -Action $a -Trigger $t
   ```
7. **The Agent Dashboard (optional).** `pwsh -File usage-app-install.ps1` in the rotator folder installs it: a local page on
   `http://127.0.0.1:8787/` and a Start-menu entry, **Agent Dashboard**. `-Uninstall` removes it.
   The window opens `/dashboard`, and its shortcut carries the matching taskbar identity, so Windows keeps its icon off other Chrome windows.
   If you installed it before this change, run the installer again and re-pin it.

**What each dashboard tab needs** (a tab you have not set up shows a note instead of numbers):

| Tab | Needs | Optional extras |
|---|---|---|
| Claude | accounts added with `claude-rotator` (step 4); readings appear once the rotator has probed a seat (`--status`, or the watcher) | Banked reset credits need a full Claude login for that account, which the desktop app keeps: sign in to the account in the app and capture it with `claude-account --capture <label>` (a setup-token cannot read them). Switch buttons need the desktop app for the App role. |
| Codex | the Codex CLI; one saved login per seat in `%USERPROFILE%\.codex\homes\<label>\`; readings come from each seat's usage cache there and from the Codex session logs | `codexUsageScript` lets Refresh update Codex; `codexRedeemScript` adds Apply reset; the `codex-app-rotator.ps1` that comes with this repo, next to the dashboard, adds switch buttons. The two scripts are off until set. |
| xAI | the Grok CLI, signed in (`grok`) | none |
| Gemini | the Antigravity app signed in once (its login is read from the Windows Credential Manager; the app need not be running). Older Antigravity versions with no saved login fall back to the running app's language server | none |
| Kimi | Kimi Code (`kimi` on PATH, or `~/.kimi-code/bin`), signed in (`kimi`, then log in). A provider with no account at all, only a "not signed in" row (Kimi installed but never signed in, or signed out with no reading kept; the same for Gemini, Grok and Muse), is marked `signedOut` and has no tab and no panel on the main page, and no Settings tab (Claude and Codex always keep theirs), until it has one; a provider that is not installed is not listed by the main page at all and has no Settings tab either (`tabShown` in `settings.js`, `usage-sim.test.js`) (`SIGNED_OUT_NOTES` and `build` in `usage-history.py`, selftest for each of the four notes; `quotaTabs` in `usage-sim.js`, `usage-sim.test.js`; the page and Settings wiring is built, no test). A provider whose reader fails keeps its tab and its note | none |
| Muse (Meta) | Muse Code 1.4.13 or later, with `muse` on PATH and logged in. The dashboard reads `muse usage --json` and uses the text parser for non-JSON output. Missing values stay unknown. Without `muse` on PATH the tab does not appear | none |

> Supersedes the old seat-based design. There are **no** separate `CLAUDE_CONFIG_DIR`
> seat directories anymore (`~/.claude-seat2`, `~/.claude-seat3`). An empty/missing seat
> dir is exactly what used to make account C open with no skills and no session history.

## How it works

A long-lived token from `claude setup-token` lives in a separate auth class and is **not**
revoked when you log into another account, so switching is just a matter of pointing the
right places at the right token. Each switch updates **three** sync points so every kind
of session follows:

1. `~/.claude-cli-accounts/.active` — the pointer the `claude` wrappers read on each launch.
2. `CLAUDE_CODE_OAUTH_TOKEN` (User + Process env) — used by terminal / VS Code sessions.
3. `~/.claude/.credentials.json` (`claudeAiOauth.accessToken`) — used by **app-spawned**
   sessions, which ignore the env var. Its expiry is pushed +10 years and the refresh token
   blanked, so Claude Code can't silently refresh back to the previous account.

Because the config dir is shared, **all sessions read/write one store** (`~/.claude/projects`).
Nothing needs to be synced between accounts.

## Commands — rotator

Run as `claude-rotator <cmd>` (alias `claude-cli-account <cmd>`).

| Command | Aliases | What it does |
|---|---|---|
| `--status` | `--st` | Active account, all profiles, token fingerprints |
| `--list` | `--ls` | List captured account profiles |
| `--switch <label>` | `--account` / `--acct` / `--use` / `--to <label>`, or just `<label>` | Make `<label>` the active account (updates all 3 sync points) |
| `--rotate [label]` | `--toggle` / `--swap` / `--next` | Cycle to the next account — or, with a label, switch straight to it (`--rotate E` == `--switch E`) |
| `--usage` | `--u` | Session (5h) + weekly (7d) usage for every account |
| `--best` | `--headroom` | Rank accounts by headroom and name the winner. `best` is also a switch target: `--switch best` / `--rotate best` |
| `--capture <label>` | `--save` / `--add <label>` | Paste a setup-token (from `claude setup-token`) and store it |
| `--import <label> <file>` | | Load a setup-token for `<label>` from a file |
| `--clear` | `--none` / `--logout-local` | Unset the env var → revert to the stored login |
| `--help` | `--h` / `--?` | Help |

**Modifiers:** `--refresh` (bypass the usage cache for live numbers) · `--no-usage` /
`--quiet` (skip the usage table normally printed after a switch/rotate).

**Speed (why it is fast again — 2026-08-13).** A switch used to take ~53s. Two causes, both fixed:

1. `[Environment]::SetEnvironmentVariable(...,'User')` took **48s** on this machine. After
   writing the registry, .NET broadcasts `WM_SETTINGCHANGE` with `SendMessageTimeout` and
   waits on every top-level window (~1s each for a busy Electron app; there were 27 windows).
   Now it writes `HKCU:\Environment` directly and fires the same notification with
   `SendNotifyMessage` — fire-and-forget, so nothing is lost, we just don't block.
2. The usage table cost ~27s: two live API probes per account, **serial**. The haiku probe
   answers in ~1s but the `claude-fable-5` probe spends **6–11s queued server-side** before it
   returns headers (streaming + `ResponseHeadersRead` does *not* help — the wait is admission,
   not generation), so the wall clock was the sum of ten round-trips. Now all ten fire at once,
   so the wall clock is the slowest *single* probe.

**Who reads live, who reads cache** (owner ruling 2026-08-13: *"`--status` should be live data,
not cached"*):

| Command | Reads | Cost |
|---|---|---|
| `--status` (incl. bare `claude-rotator`), `--usage` / `claude-usage` | **always live** | 5–13s, whatever the slowest fable probe queues at; 23 haiku + 32 fable tokens per allowed account (measured) |
| the readout after `--switch` / `--rotate` | cache only, never probes | ~2s total |
| anything with `--no-usage` / `--quiet` | no readout | ~2s |

A live `--status` rewrites the cache on its way out, so the readout on your next switch is as
fresh as your last status. Cache TTLs (switch/rotate readout only): 300s session/weekly, 3600s
fable — a 7-day window, so 1h stale is under 1% drift. `--refresh` is now the default for
`--status`/`--usage` and remains accepted as a no-op.

⚠ The 5–13s spread on a live read is **server-side queueing on the fable probe and nothing this
script controls** — the same command measured 4.9s and 12.8s minutes apart. Don't chase it as a
regression.

## Picking an account with headroom (`--best`)

`claude-rotator --best` lists usable seats in the order the watcher would rotate to them —
soonest weekly renewal first — and names the winner.
`--switch best` / `--rotate best` switch straight to it. Capped and **Fable-capped** accounts are
excluded outright, not merely ranked last — Fable runs merge-pr's Gate C. A cap still counts when
the live probe answered without reading it: a non-2xx carrying none of `status`, `s5_stat`,
`w7_stat` or `s5_util` (for Fable: none of `oi7_stat` or `oi7_util`). The cap kept in the seat's
`usage-cache[-fable].json` then counts until its own reset. Without a usable reset, it counts for up
to seven days from the cached reading. A new reading can replace it sooner (a 2xx, or a non-2xx
carrying one of those fields). The proxy saves a Fable rejection to `usage-cache-fable.json` even
when the response has no Fable utilization. The last measured utilization keeps its original
timestamp, unless that timestamp is in the future (a clock set back), when the rejection is saved alone. A proxy Fable rejection kept in the default cache (an older proxy's only copy, the backup when
the Fable cache write was skipped, a Fable-only response nested under the default reading, or one stored at the top level
because the seat had no readable default reading), with or without utilization, survives default-model refreshes
until a newer Fable reading supersedes it. A proxy Fable allowance kept the same way supersedes an
older Fable cache rejection.
A Fable probe that fails
(any unknown reading, e.g. the network, a model-catalog HTTP or parse error, no token) still reads
as not-capped, as any unknown Fable reading does (see the inference note below; #20).

Weekly is shown but does **not** rank an account down: it is cap-only, and penalising a high-weekly
account would be backwards when the goal is to burn that window through to 100%. This is the
Claude-side counterpart of `codex_failover_review.py`'s `pick_account`.

⚠ **Bare `--rotate` still cycles blindly** (A→B→C→D→F→G) and will happily land you on a capped seat.
`--rotate best` is the one that thinks. Whether the blind cycle should be replaced is open.

## Automatic rotation (`--check-rotate`)

⟨owner directive 2026-08-16 — his words: `~/.claude/CLAUDE-provenance.md` →
`rotator-session-only-caps-and-ping` and `rotator-90pct-weekly-renewal-order-no-fable-poll`
(both supersede the thresholds in the two earlier entries)⟩

The **`Claude usage auto-rotate`** task runs every **5 minutes**, hidden (via
`check-rotate-hidden.vbs`, the same shim pattern as `sync-app-history-hidden.vbs`).

**Three windows, three treatments — this is the whole design:**

| Window | Treatment | Why |
|---|---|---|
| **session (5h)** | **Proactive** — rotate at **85% projected**, not 85% observed | Unused session quota is barely lost: the window refills in hours and you come back to it. Rotating early is close to free, and that is what pays for the margin. |
| **weekly (7d)** | **Cap-only** — burn to 100%, rotate on rejection | Rotating a weekly window early **wastes** it. It does not refill for days. |
| **fable (7d)** | **Cap-only**, watched **risk-armed** | Same reasoning. Baseline is always free; probing arms only within 20 points of the cap. See below. |

**One probe, flat, every 5 minutes.** Haiku on the active account, 23 tokens. Weekly rides that
same response for free — both its `rejected` status and its **reset epoch**. No ramping as the
wall approaches: that existed to protect a bar near 100%, and at 90% there is margin to spare.

**The bar is tested against a PROJECTION, not the raw sample** (2026-09-22). "At 90% there is
margin to spare" was true at 2026-08 burn rates and false at 1–3 points/minute, where one probe
interval burns more than the entire 10-point gap between the bar and the wall. The watcher had
been arriving at **104%** — past the wall, seat already 429ing — and the log said
`session at 104% >= 90%`, which reads like a late trigger but is really a bar that was jumped
clean over. It now reads the slope between the two samples it already pays for and trips the
bar on `s5 + rate × interval`. Rising samples only, so a window reset cannot manufacture
a rate. **No extra probe, no extra tokens, and the probe cadence is still flat** — this is not the
frequency ramping the owner deleted. At today's 85 bar an idle seat rotates at 85%; a seat burning
3 %/min rotates at 73%, which is the same rule, not a second one.

This is the owner's pre-authorised remedy firing: the 90% bar was **explicitly provisional**
("if it fails, we'll lower"), and `CLAUDE-provenance.md` →
`rotator-90pct-weekly-renewal-order-no-fable-poll` names the trigger as *"a session capping before
a rotation lands"*. That happened on 2026-09-20 and again on 2026-09-22. Projecting rather than
flatly lowering the number was the **agent's** substitution — it lowers the effective bar only when
burn warrants, instead of giving up headroom on quiet days.

**The bar does not apply once the active seat is already capped** (2026-12-10). The 85 bar is a
margin for a seat that still works; once sessions are blocked it protects nothing. On 2026-12-10
01:08–01:21 and 2026-12-09 15:26–16:01 the watcher saw the cap in seconds, then logged
`NO USABLE TARGET` for 13 and 35 minutes while B/A (85–87%) and D/A (85–88%) sat uncapped but over
the bar. So when `$capped` is set, or the active seat is a desktop-app seat (#98), `Invoke-CheckRotateCore` calls `Select-RotationTarget -OverBarFallback`:
one ranking, one pass. Seats under the bar are tried first in the usual order, then every other
usable seat, least used first. Each seat's Fable probe runs once, so a Fable-rejected seat is never
retried. Capped, fable-capped, access-refused and desktop-app seats stay excluded. Other proactive
triggers keep the 85 bar, and so does a **Fable** cap: that is today's behaviour, left unchanged,
so Fable and Gate C sessions wait until another seat is under the bar. Whether a Fable cap should
relax the bar too is the owner's call, not decided here.
Downside: a seat taken at 85–99% can cap again within minutes; the 3-per-10-minutes rate cap is
what stops a loop (it also means a rotation can be delayed by up to 10 minutes). After an over-bar
rotation, until that seat caps or another frees up, every tick logs the red `TRIGGER` /
`NO USABLE TARGET ... Owner action needed` pair for it: that is the designed state, not a fault. Agent decision, not an owner ruling. Test: `test-rotate-projection.ps1` §13.

**The bar is 85 as of 2026-09-23 — the owner lowered it after a third cap, and the projection did
not save that one.** Seat C capped at 100% on 2026-09-23 16:29. ⚠ Be exact about why, because the
obvious reading is wrong and this note was first written with it: **90 was not too high for that
seat.** C burned a slow steady ~0.34 %/min, at which the projection trips at 88%, and C reached 88%
at about 15:55. The probe in that window — 16:00:41 — **failed**, one of four logged
`HttpClient.Timeout of 12 seconds` failures during the climb. So the 90 bar left a trigger window
roughly 35 minutes wide and a ~29-minute blind spell swallowed it whole.

Two things follow, and they are different fixes for different halves:

- **The probe now retries once before the watcher goes blind**, and its back-off uses
  `$SessionProbeSec` rather than a bare 300 — that 300 was the tick race from the success path
  living on in the failure path, turning one failed probe into ten minutes blind instead of five.
  That is the actual cause fix. Ranking the other seats does the same for a usage probe that got no answer
  within 12 s, and only for that (`Invoke-PrefetchProbe`; tested in `test-cli-access-fallback.ps1`): on
  2026-12-28 two checks ended in NO USABLE TARGET because the probes timed out. It adds one more round of probes: with up to 12
  probes (six seats for `--best` and `--switch best`) about 24 s of probe timeouts, 48 s for both rounds; longer with more
  probes, and longer in wall-clock time on a very slow PC. It applies in every command that ranks the seats: the scheduled check,
  `--check-rotate --now`, `--ensure-cli-seat`, `--best` and `--switch best`. Fable probes and the desktop-app seat are not
  asked again. The log and `--best` call a seat the network gave no reading for "no answer", not unusable, unless it is the
  desktop-app seat, its last saved reading has a cap still in force, or its subscription access was refused.
  A seat that answered with an error and no usage figures stays usable, but only as a last resort: it comes after every
  seat with a measured session figure and is shown as `n/a`, not 0% (`Rank-Accounts`, `Select-RotationTarget`). When no
  seat is usable, one that is refused or signed out is named as such, not counted as capped (`Get-NoSeatText`).
- **The bar at 85 is the margin**, not the cure: it puts ~44 minutes between the first
  trip-eligible probe and the wall at that burn rate, against the ~29-minute worst blind spell
  observed. The agent proposed 75 (~74 min, 2.5x the spell); the owner chose **85** on churn
  grounds — 75 rotates every seat roughly 75 minutes earlier than 90 did, which he judged too many
  switches a day. 85 is ~1.5x the worst spell, so the probe retry now carries more of this than the
  bar does. The self-check pins a 40-minute floor (`bar leaves >40 min before the wall at the
  slowest capping burn`), which passes 85 and fails 90, so raising the bar back fails a test rather
  than a seat.

The cost, which he has ruled on twice: an idle seat now rotates with 25% of its session window
unspent. It refills in ~5h and you come back to it.

**`$SessionProbeSec` is 240, deliberately not 300.** The task ticks every 300s and `$now` is read
*after* pwsh startup, measured between ~1s and ~25s depending on load. At 300 the next deadline
landed within a second of the next tick, so any tick that started faster than its predecessor
**skipped the probe entirely** for another five minutes. Measured over 549 logged triggers: 321
correct 5-minute gaps against 39 of 10 minutes and 9 of 15–30 — about 13% of probes silently lost,
and worst exactly when the machine is busy, which is when burn is fastest.

**Fable is watched risk-armed, never on a clock** (owner, 2026-08-16). The baseline is always
acquired **free**: `Select-RotationTarget` probes the candidate's Fable window on the way in, and
`--usage`/`--status`/`--best` all write `usage-cache-fable.json`. The watcher reads that file, so
it never pays to discover where Fable stands — only to watch it once that matters.

| Fable % | Distance to cap | Probe interval |
|---|---|---|
| below 80% | > 20 | **disarmed — no probe at all** |
| 80% | 20 | 1 hour |
| 90% | 10 | 30 min |
| 95% | 5 | 15 min |
| 99%+ | 1 | 15 min (floor — never more often) |

Interval is **3 min per remaining point**, floored at 15 min, ceiling 1 hour — the owner's numbers,
2026-08-16. That slope tracks the measured burn rate **1:1** (peak ~5 points per 15 min ≈ 0.33/min,
so ~3 min per point) rather than halving it for margin, and the reasoning is the whole point:
**the seat is not going to rotate out before Fable burns out anyway, so there is nothing to play
safe against.** Detecting the cap up to 15 minutes late costs nothing real — a session waiting on
Gate C simply waits.

Why this is cheap: a **capped** account 429s instantly and spends nothing, so the only state that
costs anything is "high but not yet capped". A quiet day costs **zero** Fable tokens; a seat parked
at 90% costs 48 probes/day (~1.5k tokens), and at the 15-min floor at most 96/day (~3k).
An armed Fable probe that is refused outright (a 403 subscription refusal) rotates the active seat at once, through the same access trigger as a refused Haiku probe.
A Fable rejection that comes with no utilization rotates the active seat too: an armed probe's 429, or a cap found in the cache on any tick, armed or not (a status-only rejection the baseline cannot show, or the default cache's proxy Fable reading). Each observation is counted once, and the baseline then counts as the cap (100%), so the ladder stays armed at its 15-minute floor and re-probes a seat it could not leave.

⚠ **No safety net, by explicit choice.** While disarmed nothing re-reads Fable, so a seat that
climbs past the arming line with no rotation and no manual `--usage`/`--status`/`--best` in between
stays dark until one of those happens.

⚠ **The self-write trap, if you ever touch this code:** record the CACHE's timestamp after a probe,
never `$now`. `Get-UsageCached` stamps the file a second or two later than the caller's `$now`, so
storing `$now` leaves our own write looking newer than the baseline on the next tick — which
re-seeds, zeroes the interval, and probes again every tick, silently collapsing the ladder back
into flat polling. Caught in testing 2026-08-16, not in review.

**Target order: soonest WEEKLY renewal first.** Among seats with session headroom, the one whose
weekly window renews soonest wins — that quota is use-it-or-lose-it, and burning the most
perishable first is the same reasoning as `codex_failover_review.py`'s weekly-regime tiebreak. It
costs nothing to know, since the reset epoch arrives on the probe already paid for.
A seat needs **10 points of session headroom below the bar** (owner, 2026-08-16) to compete on
renewal date; without that guard a seat at 89% would win on renewal alone and re-trigger minutes
later. If nobody is roomy, it falls back to most session headroom.

**The seat `claude-account` is on is NEVER a rotation target** (owner, 2026-08-16). The desktop app
and the CLI would draw on one account's quota, so rotating onto it burns that seat twice as fast
and takes the app down together with the CLI. Detected from the app's live account uuid in
`%APPDATA%\Claude\config.json`, mapped through `~/.claude-app-seats/<seat>/owner-uuid.txt` - the
same ground truth `claude-app-rotator.ps1` uses, and for its reason: that script's `.active`
pointer drifts whenever you log in or out inside the app by hand, so it is only the fallback.
The exclusion lives in `Rank-Accounts`, so `--best` honours it too; an explicit
`--switch <label>` onto an app seat takes effect, but the watcher (since #98) moves the CLI off it again at its next check (<= 5 min), so it is not a way to share an app seat. No label is reserved by letter. Profiles kept
under `~/.claude-cli-accounts/.inactive` are old identities, not candidates, because that
directory is hidden. A subscription-disabled 403 (`oauth_org_not_allowed`) is a different event:
the active seat is refused and the watcher rotates. A timeout is not that refusal and does not
mark every seat disabled.

**After a CAP rotation only, running sessions are pinged** that their quota is back
(`claude-resume-sessions.ps1 -OwnWindowOnly`, which injects with `WriteConsoleInput` and steals no
focus — the VS Code path, which kills and relaunches, is deliberately never used here). A
*proactive* session rotation does not ping: nothing was blocked, so there is nothing to resume and
a ping would only interrupt.

**The notification runs after the check lock is released (#142).** It used to run inside it, and on 2026-12-28/29 it held the lock for up
to 17 minutes, so no check could switch seats. `Invoke-CheckRotate` now releases `Global\claude-rotator-check` first and then calls
`Ping-ActiveSessions`, which takes a lock of its own (`Global\claude-rotator-notify`): a second notification waits for the first and then
looks at every session again. A notification that fails or runs longer than 30 minutes is stopped and logged; the switch stands either way.
Claude Code's own search helpers (`rg --ant-search-server`, image name `claude.exe`) are not sessions and are left out
(`Test-SearchHelper` in `claude-resume-sessions.ps1`); they were most of that time. Tests: `test-resume-last-exchange.ps1`, `test-cli-access-fallback.ps1`.

⚠ **A SESSION cap counts as a cap — it did not until 2026-09-22, and that is why stalled review
sessions were never woken.** `Invoke-CheckRotate` classified only `w7_stat` and the Fable status,
never `s5_stat`, so the one window that actually blocks a running session rotated with `$capped`
unset and `Ping-ActiveSessions` was simply not called. `Rank-Accounts` had tested `s5_stat` all
along; only this branch had not. The 2026-09-22 10:06 rotation off a seat at **104%** woke nobody,
while the 2026-09-20 02:56 Fable cap pinged two sessions — same code, different window.
This does **not** widen the owner's ruling: the recorded reason a proactive rotation stays silent
is *"nothing is blocked then, so there is nothing to resume"*, and at 104% the seat is 429ing and
things are very much blocked. The projection fix above should make this branch rare; it is the
backstop for when the seat caps anyway.

**Only sessions a limit actually stopped are pinged (owner, 2026-10-30).** A finished (merged)
session, one parked on a question, and one still working all get nothing: a nudge there just
burns a turn of tokens. `claude-resume-sessions.ps1` reads `~/.claude/sessions/<pid>.json` for the
session id and status, and pings only an idle session whose newest real exchange is the CLI's
`rate_limit` / `billing_error` stop. A `busy`, `waiting` or `shell` session is never touched. If the
session file or transcript can't be read, it pings anyway (fail-open) and says so. `-All` restores
the old ping-everyone behaviour. The rotate log counts the skips (`skipped N not stopped by a limit`).

**The ping count reports what the injector confirmed.** It used to count the
`Own-window session pid` header, which `claude-resume-sessions.ps1` prints *before* attempting
`WriteConsoleInput` — so a failed inject was logged as a successful ping, in the one line you would
read to find out whether the sessions were woken. It now counts `OK injected into PID` and names
the shortfall. Attachability is worth re-checking after a terminal-default change; a harmless probe
that writes zero key records is
`pwsh -NoProfile -File Inject-ConsoleInput.ps1 -TargetPid <pid> -Text '' -NoEnter`.

**Ranking is by the SESSION window alone.** Sorting by the worse of session/weekly penalised a
high-weekly account, which is exactly backwards once weekly is something you want burned to 100%.
Capped and Fable-capped accounts are still excluded outright.

**Selection probes haiku for everyone and fable for one.** Probing fable for all five up front put
**2m14s** between `TRIGGER` and `ROTATED` in the 2026-08-16 03:06 log — long enough to look broken
and to burn several more points. Now it ranks on haiku (~1s, all accounts at once) and pays for a
fable probe one candidate at a time, normally exactly one. Measured trigger→decision: **4s**.

**Measured probe cost** (from the API's own `usage` field, not an estimate): **23 tokens** per
haiku probe, **32** per fable probe. Steady state is one haiku probe per 5 min — **~6.6k
tokens/day** — plus zero Fable while disarmed.

⚠ **Agent inference, not his words — confirm before relying on it:** only the Fable **arming line**
(20 points from the cap); the 1h/30min/15min rungs and the never-more-often-than-15-min floor are
his. Also inference: treating an unreadable fable status as not-capped; refusing
to rotate at all when nothing qualifies; and pinging only after a cap, not after a proactive
rotation. The **90% / 5 min** bar IS his ("Let's try 90%/5min. If it fails, we'll lower.") —
explicitly provisional, so if a session caps before a rotation lands, lower it.

⚠ **It failed three times — 2026-09-20 05:06, 2026-09-22 10:06, 2026-09-23 16:29 — and the bar is
now 85, which IS the remedy he named.** What shipped 2026-09-22 was the agent's substitution: keep
90, test it against a one-interval projection. That measurably works for fast burn (clean rotations
at 85%, 87%, 88%, 89% off 0.7–2.3 %/min) but did not save the third cap, which was slow burn plus a
failed probe. On 2026-09-23 he said to lower the floor; the agent proposed 75 from the blind-spell margin above
and **he chose 85**, rejecting 75 as too much churn. Also agent inference: that a **session** cap should
ping (his ping ruling names weekly and Fable, because he never contemplated the session window
capping at all; the recorded *reason* for the proactive-rotation silence is "nothing is blocked
then", which does not hold at 104%), and the probe retry.

### What rotation does and does not disturb

Rotating does **not** disturb unattended terminal sessions — they keep running through it
(owner, from practice, 2026-08-16). App work needs a close-and-reopen regardless, so it is
unaffected by this either way.

The one case where a session *is* pinned to its launch account: sessions started through the
pwsh `claude` wrapper, which injects `CLAUDE_CODE_OAUTH_TOKEN` — a process's environment cannot
be changed from outside, so those hold their original token until they restart. That is what
`claude-resume-sessions.ps1` is for, and why its header says a VS Code session must restart.
Unattended windows are not launched through the wrapper, so they authenticate from
`~/.claude/.credentials.json`, which `--switch` rewrites.

⚠ The fable window can only be read with a real `claude-fable-5` call — the `7d_oi` headers are
absent from a haiku response (verified 2026-08-13). So there is no cheap way to keep that column
live; the cache is the answer.

## Local rotate proxy (2026-10-30)

`claude-rotate-proxy.py` (in the rotator folder) is a small stdlib-only pass-through proxy on
`127.0.0.1:18484`. It takes two ideas from doxaras/claude-rotate (MIT) and nothing else:

1. **It reads usage off every real response.** The `anthropic-ratelimit-unified-*` headers,
   including the Fable `7d_oi` ones when a Fable request goes through, are written to the same
   `<label>\usage-cache[-fable].json` files a probe writes, tagged `src=proxy`. The watcher uses a
   proxy reading younger than 2 min instead of probing (except a Fable rejection it has already
   counted: each observation is counted once, on its own clock, so a second check probes live),
   and the Fable ladder picks it up as a free baseline. This closes the blind spells behind the 09-20/09-22/09-23 caps.
2. **A quota 429, or an explicit subscription-disabled 403, retries on the next seat.** When a
   window is `rejected`, or the body is an `oauth_org_not_allowed` / "subscription access disabled"
   403, the proxy runs `--check-rotate --now --source proxy` and retries the request once on
   whatever seat that picked. A per-minute burst 429 is passed through untouched. A timeout or any
   other status is not an access refusal and does not mark seats disabled. No seat letter is
   reserved; the only seat kept out of automatic targets is the desktop app's current identity.

The proxy never picks an account. It always sends the **active** seat's token, re-read on every
request, so a running session follows a rotation without restarting. Only requests carrying one of
the rotator's own setup-tokens are re-pointed; any other token is forwarded unchanged.

**What it covers:**
- Sessions started with the `claude` profile function. The function checks the port at launch:
  if the proxy is down you get a direct session, never a broken one.
- merge-pr review windows. `merge_pr_launcher.py` → `_child_env` sets `ANTHROPIC_BASE_URL` when
  the proxy is up.

**What it cannot cover: desktop-app Code tab sessions.** The app sets
`ANTHROPIC_BASE_URL=https://api.anthropic.com` itself, and that beats every settings file. This was
tested 2026-10-30 with the app's own 2.1.309 binary and `--setting-sources=user,project,local`:
- project/local `env` never sets the base URL;
- `--settings` env sets it only when the process has none.

So close/rotate/reopen stays for the app.

| | |
|---|---|
| Task | `Claude rotate proxy`: at logon, re-launched every minute. A running instance makes the relaunch a no-op, so a dead proxy is back within a minute. |
| Health | `Invoke-RestMethod http://127.0.0.1:18484/__proxy/health` — `ok` is false while the active seat's subscription-disabled cooldown is in force (or for 30 minutes after the watcher found every seat exhausted). A live process with a refused seat is not healthy. |
| Log | `~\.claude-cli-accounts\.proxy-log.txt` (rolls at 1 MB) |
| Opt out | `$env:CLAUDE_ROTATOR_PROXY = "0"` for the `claude` function; `MERGE_PR_ROTATE_PROXY=0` for review windows |
| Tests | `claude-rotate-proxy.py --self-test`; `claude-rotate-proxy-test.py` (fake upstream, sandbox seats: quota 429 → rotate → retry, a running session follows, foreign token untouched, no-target returns the original 429) |

⚠ Every proxied terminal session depends on the proxy for its whole life. If it dies mid-session,
that session's requests fail until the task restarts it (≤1 min). Claude Code retries connection
errors, so this usually shows up as a pause, not a failure.

**Also new on 2026-10-30:**
- **`--check-rotate --now [--source X]`** skips the probe schedule and looks immediately. The
  proxy and the StopFailure hook use it. A `--now` check trusts a proxy reading only when that
  reading already shows a rejection; otherwise it probes live, because the session that hit the
  limit may not have gone through the proxy. A burn rate is projected only from samples at least
  2 min apart. Checks are serialised by a mutex
  (`Global\claude-rotator-check`), so the task, the hook and the proxy cannot rotate twice off one
  reading. Notifying sessions is outside it (#142, above).
- **StopFailure hook.** `stopfailure-rotate.py` (next to `claude-cli-account.ps1`) is registered in
  `~\.claude\settings.json`. When any session stops on `rate_limit` / `billing_error`, or on a
  subscription-disabled 403 (`oauth_org_not_allowed`), it launches `--check-rotate --now` and
  returns at once. If the hook event has no `error` field, it reads only the transcript's newest
  API-error token. A normal stop does not fire. This is the backstop for sessions that don't go
  through the proxy. On a 403 refusal it first writes the refusal marker (`<seat>\access-disabled.json`,
  as the proxy does) for the seat the stopping session ran on, found by matching its
  `CLAUDE_CODE_OAUTH_TOKEN` against the seats' `token.txt` (never `.active`, which another session may
  have moved), so the `--now` check takes its refusal path, fallback included. A session without that
  variable (an app-spawned one) marks nothing, and neither does one going through the rotate proxy
  (`ANTHROPIC_BASE_URL` at its loopback port): the proxy swaps in the active seat's token, so it records
  refusals itself (`session_seat`, `via_proxy`, `mark_refused`; `test-stopfailure-rotate.py`).
- **Rate cap.** The watcher refuses a 4th rotation inside 10 min (`$RotateCapCount`/
  `$RotateCapWindow`), logs `RATE CAP`, and returns 3. Three rotations that fast mean every seat is
  failing.
- **Capture guards.** `--capture`/`--import` refuse a token already stored under another label,
  and refuse to overwrite a label holding a different token unless `--replace` (the old token is
  kept as `token.txt.bak-<stamp>`). Storing a different token drops the seat's refusal marker
  (`access-disabled.json`) and its cached readings (`usage-cache[-fable].json`), which belonged to the old one.
  Every refusal marker (written by the proxy, the rotator's probe and the StopFailure hook alike) names the refused token's fingerprint (`tok`: the first 16 hex characters of its SHA-256) and is ignored once the seat holds a different token, so a late refusal of a replaced token cannot disable its healthy replacement (a marker without `tok`, from older code, is honoured until it expires).

## Commands — PowerShell profile shortcuts

| Command | What it does |
|---|---|
| `claude` | Launch the **current** active account in the shared config (no switch — fastest) |
| `claude1` / `claude2` / `claude3` / `claude4` | Switch to account **A** / **B** / **C** / **D**, then launch (shared config). Seat E was removed 2026-10-12, so there is no `claude5`; `claude6` / `claude7` still map to **F** / **G** |
| `claude-both` | Open two shared-config windows on the active account |
| `claude-rotator <args>` | The rotator CLI (table above) |
| `claude-cli-account <args>` | Same as `claude-rotator` |
| `claude-usage [--refresh]` | Usage table for all accounts |
| `claude-sync-history [-Cwd <path>]` | Copy the **desktop app**'s session records to every seat that lacks them (sessions run only in the terminal are never added), and archives old sessions on every seat (see "Desktop app session history" below) |
| `claude-account <args>` | Switch the **desktop-app** login (separate tool: `claude-app-rotator.ps1`) |
| `claude-kill` | Kill background CLI `claude` processes (leaves the desktop app alone) |

`claude1/2/3/4/5` print the switch + usage before the REPL starts; plain `claude` never
switches, so it launches instantly.

## Add a new account / seat (both rotators)

Each seat is just a label (A / B / C / D / …). **Nothing is capped at three** — both
rotators enumerate whatever profiles you've captured and `--rotate` cycles all of them.
To add one end-to-end (example below uses `D` = seat6@example.com):

**CLI rotator**
1. Log into the target account in a browser, then mint a long-lived token:
   ```
   claude setup-token
   ```
2. Store it under the label, and set its display email:
   ```
   claude-rotator --capture D        # paste the token when prompted
   claude-rotator --import  D C:\path\to\token.txt   # or load from a file instead
   notepad %USERPROFILE%\.claude-cli-accounts\D\email.txt   # e.g. seat6@example.com
   ```
3. Switch to it any time: `claude-rotator --switch D` (or just `claude4`).

**Desktop app rotator** (separate login store — run with the app fully CLOSED)
1. Open the app, log in as the target account (Settings → Log out → log in), then quit it.
2. Capture that login under the **same label**:
   ```
   claude-account --capture D
   ```
3. Switch any time: `claude-account --switch D` (or `--rotate`, which now includes D).

The `email.txt` you set on the CLI side is reused by the app rotator's display, so both
tools label the seat with the same address.

## App subagent guard (`app-subagent-guard.py`, 2026-12-02)

A PreToolUse hook on the `Agent` tool that enforces the owner's rule 3e: agentic work runs in a
terminal session, not the desktop app. In a desktop-app session (`CLAUDE_CODE_ENTRYPOINT=claude-desktop`,
the same value its transcript records as `entrypoint`; also `claude-desktop-3p` and `local-agent`, which Claude Code treats as
desktop-hosted) it denies every `Agent`-tool dispatch (a skill that forks a subagent, or a workflow's agents, are not `Agent` calls and are not seen) except the
read-only types (`Explore`, `plan-reviewer`, `plan-reviewer-xhigh`, `pr-review-loop`,
`pr-review-readonly`, `pr-review-readonly-xhigh`, `web-fetch`) and a dispatch with `model: haiku` (except the types below that are denied on haiku too, and except while an environment setting may make Claude Code run a haiku dispatch on another model, below).
The deny tells the session to start the work with `py -3 ~/.claude/scripts/launch-session.py` instead (a merge review with `merge_pr_launcher.py --repo <owner/repo> --pr <N>`),
and never to re-dispatch denied work on haiku or under another type to get past the guard. That last part is
an instruction in the deny, not something the code can check: it matches agent type names, not prompts.
Every session whose entrypoint is none of `claude-desktop`, `claude-desktop-3p`, `local-agent` or `local_agent` is allowed (the CLI, SDK, VS Code, an unset entrypoint and so on).
There is no merge-pr exemption: `merge_pr_launcher.py` already starts review windows with the `cli` entrypoint, and an exemption variable would be inherited by anything started from such a window (the rotator's relaunch gives the app only a user- or machine-scope value, normally none, but other ways of starting the app need not). The hook does not parse its input in an allowed session (it only drains a piped input, so a large one cannot fail the write with EPIPE).

- **Off switch, owner only:** create `C:/Dev/Temp/ALLOW-APP-SUBAGENT` (any content). It is honoured for
  30 minutes from its last write, the same TTL as `ALLOW-HALACHA-EDIT`. It must be a regular file: a folder at that path is named in the deny as not a file, never honoured. An expired marker
  is reported as expired in the deny, so it never reads as "no override"; a marker dated more than a minute in the future does not count as live, and the deny says it is future-dated and when it would become live. Every dispatch a live marker lets through that would otherwise have been denied is logged, unless the state directory cannot be written.
- **Deny log:** one JSON line per deny, and per dispatch a live owner marker allowed that would otherwise have been denied, in `~/.claude-shared/state/app-subagent-guard/denies.jsonl`
  (time, session id, cwd, subagent_type, model, entrypoint, reason: `denied`, `unreadable input`, `internal error` or `allowed by owner override` (or `allowed by owner override; internal error`), with `; override expired` (or `; override future-dated`) added to a `denied` or `unreadable input` deny when an expired (or future-dated) marker was present). A row whose input could not be parsed carries only time, entrypoint and reason. Logging is best effort: a row is lost if the state directory cannot be written, and two hooks appending at the same instant on Windows can collide.
- **Entrypoints seen:** each distinct `CLAUDE_CODE_ENTRYPOINT` value the hook meets, in any session, gets one file (named with a checksum of the exact value, which is its content) in
  `~/.claude-shared/state/app-subagent-guard/entrypoints-seen/`. If an app update renames `claude-desktop`, the guard stops
  enforcing, and the new name shows up there. On each rebuild the Agent Dashboard shows one advisory for unfamiliar markers
  (anything outside the four app spellings above, `cli`, `sdk-cli` and `claude-vscode`, including an unset entrypoint).
  A `cli` or `sdk-cli` with `TERM_PROGRAM=claude-desktop` leaves a separate empty `desktop-cli.signal` there, even if the CLI
  was already seen. This also prompts a review, not a change to dispatch permissions. Both are historical signals, not proof
  of a desktop session. Check the local inventory against the installed app; move reviewed markers out of the directory to clear
  the advisory on the next rebuild. A repeated observation recreates the marker. The dashboard checks at most 32 entries,
  uses filenames only and shows no names or values. A larger or unreadable inventory prompts a manual check.
- **Fail-closed in the app:** unreadable input or an internal error denies; a live owner marker still allows. Both are logged. Stdlib only.
- **Denied in the app on purpose:** hameishiv's authoring reviewers (`migration-reviewer`, `security-reviewer`,
  `edge-function-reviewer`, `i18n-checker`). They run during authoring, which rule 3e puts in the terminal. They are denied on haiku too, as are `implementer` (the implementation agent itself) and `fork` (which ignores a model override); so a dispatch naming one of these types is denied on haiku. Separately, while `CLAUDE_CODE_SUBAGENT_MODEL_FORCE`, a `CLAUDE_CODE_SUBAGENT_MODEL` or `CLAUDE_CODE_WORKFLOW_SUBAGENT_MODEL` that is neither empty nor a haiku id (`inherit` included: it means the parent's model), a non-haiku `ANTHROPIC_DEFAULT_HAIKU_MODEL` (which remaps the `haiku` alias) or `CLAUDE_CODE_COORDINATOR_FORCE_WORKER_INHERIT_MODEL` is set, or the session is in auto permission mode (which runs a subagent it cannot check on the parent's model; any mode other than `default`, `acceptEdits`, `plan`, `dontAsk` or `bypassPermissions`, a missing one included, counts as possibly auto), Claude Code may run a haiku dispatch on another model, so the haiku exception does not apply at all; a deny that refused haiku for that reason says so, and the deny then drops haiku from what it lists as allowed. These are read wider than Claude Code reads them, on purpose, so the hook fails closed: a flag variable (`_FORCE`, the coordinator flag) counts as set for any value other than empty, `0`, `false`, `no` or `off`; `CLAUDE_CODE_SUBAGENT_MODEL` and `CLAUDE_CODE_WORKFLOW_SUBAGENT_MODEL` count for any value other than empty or a haiku id, and `ANTHROPIC_DEFAULT_HAIKU_MODEL` for any non-empty value that is not a haiku id; and a plain non-haiku `CLAUDE_CODE_SUBAGENT_MODEL` counts even though Claude Code 2.1.335 lets a dispatch's own `model` win over it unless `_FORCE` is set. Only recognised haiku ids count as haiku: the bare alias `haiku`, or a `claude-…haiku…` id (`claude-haiku-4-5`, `claude-3-5-haiku-…`, `claude-3.5-haiku`) optionally after a Bedrock region (`us.` and the others), `anthropic.` or `anthropic/`, or a Bedrock ARN ending in one, and ending in hyphenated version numbers or a date, `-latest`, `-vN:N`, `@date` or `:beta`. Only ASCII spaces and tabs around it are trimmed. Anything else does not, including `anthropic/haiku`, a gateway alias such as `litellm/haiku`, an application inference-profile ARN with an opaque id, and non-ASCII look-alikes. The hook sees only the model a dispatch asks for, the permission mode in its input and the environment it was started with, not the model Claude Code finally picks. The deny lists haiku as allowed only when it read the input, found no setting that turns the haiku exception off, and the type is not one denied on haiku; an unreadable input or an internal error never offers it. Not covered, because the hook reads no settings files or agent definitions: an `availableModels` setting that leaves haiku out, a `modelOverrides` entry or managed `deniedModels` that redirects haiku, an agent definition whose `permissionMode` frontmatter puts the subagent in auto mode, and a built-in agent type with a pinned effort (such as a model-mix worker), for which Claude Code drops the requested model; a mix recipe normally sets `CLAUDE_CODE_SUBAGENT_MODEL_FORCE` as well, which is covered. The guard steers a cooperating session; it is not a sandbox. The variable that decides whether it runs at all (`CLAUDE_CODE_ENTRYPOINT`) comes from the environment, so a session able to change its environment (a settings `env` block, if Claude Code lets one override it) could switch it off, just as it could remove the hook's registration. For this list, names are matched the way Claude Code 2.1.335 matches a requested type: NFKC-normalised, case-insensitively, with whitespace, dashes and underscores removed (so `migrationreviewer` is denied too); any agent type that is not plain ASCII is denied on haiku outright, since this Python's Unicode data may be older than Claude Code's; and a name with colons (`plugin:name`) is denied if any part matches. The read-only list is matched exactly, so a variant spelling there is denied; it trusts the name, and where no agent has that exact name Claude Code falls back to any single agent whose name normalises the same way, or to a plugin agent named `<plugin>:<name>`, which the guard then also lets through. A new required reviewer must be added to `REQUIRED_REVIEWERS`.
- **Registration** (in `~\.claude\settings.json`, `hooks.PreToolUse`, next to the other `Agent` guards):
  `{"matcher": "Agent", "hooks": [{"type": "command", "command": "<python.exe>", "args": ["-I", "<rotator folder>/app-subagent-guard.py"], "timeout": 15, "onFailure": "block"}]}`
  (`<rotator folder>` is the folder `rotator-sync --pull` installs into.) This is the exec form: with `args`, Claude Code starts
  `python.exe` directly, with no shell. A one-string `command` runs through a shell, which on Windows is PowerShell when Git Bash
  is missing, and PowerShell cannot parse a quoted interpreter path followed by `-I`; with `onFailure: "block"` that would block
  every Agent dispatch. Register it only AFTER this file is in your rotator folder
  (merged, then `rotator-sync --pull`): a missing script makes Python exit 2, which blocks every Agent dispatch in every
  session, terminal included. `onFailure: "block"` adds the other failures to that: a missing or moved `python.exe` (re-check
  the interpreter path after a Python upgrade), and a run that passes the 15 s timeout (a cold start on a badly loaded machine),
  which would also block a terminal dispatch.
  The exec form needs a Claude Code whose hooks take `args` (2.1.332 and 2.1.335 do). An older one may ignore `args` and start
  bare `python.exe` with the hook input on stdin, which lets every dispatch through and logs nothing. So after registering,
  check it: in an app session, dispatch a `general-purpose` subagent and expect a `[BLOCKED] APP SUBAGENT GUARD` deny and a new
  row in `denies.jsonl`.
- **Test** (PowerShell, at Idle priority): `(Get-Process -Id $PID).PriorityClass = 'Idle'; python windows/app-subagent-guard.py --selftest`.

## Where things live

| Path | Purpose |
|---|---|
| `~/.claude-cli-accounts/<label>/token.txt` | The setup-token (**SECRET**, local-only) |
| `~/.claude-cli-accounts/<label>/email.txt` | The label's account email (display only) |
| `~/.claude-cli-accounts/.active` | Current-account pointer |
| `~/.claude-cli-accounts/.cred-backups/` | Timestamped backups of `.credentials.json` (keeps 12) |
| `~/.claude/` | The **one shared config**: skills, MCP, `projects/` (session history), `.credentials.json` |

## Desktop app account switcher (`claude-account`)

Separate from the CLI rotator above — this swaps the **desktop app's own login**
(`claude-app-rotator.ps1`), stored under `%APPDATA%\Claude`. Keeping the app
on one seat and the CLI on another is fine; they're independent systems.

**Run from a plain terminal with the app fully quit** — capture/switch/rotate need it closed,
and quitting also ends any Claude session bridged through the app, so never run it from inside
a Claude session.

| Command | What it does |
|---|---|
| `claude-account --status` | App state, live account + account UUID, captured profiles |
| `claude-account --switch <label>` | Back up the current login, load profile `<label>` |
| `claude-account --switch <label> --relaunch` | Close the running app first (asks it to quit with the end-session messages Windows sends at log-off, WM_QUERYENDSESSION then WM_ENDSESSION, flagged ENDSESSION_CLOSEAPP as the Restart Manager sends them to close an app for an installer, to the app's windows, hidden ones included, because a plain window close only hides the app to the tray; each window gets up to 5 s to answer, and once all agree the quit is delivered even to a window busy at that moment, and a window that refuses or does not answer cancels the quit at once (like Windows, the query stops at the first refusal); with no app window to ask, such as an app still starting or a crash reporter still exiting, it waits, and for the first 60 s it looks every 5 s for a window of any app instance not yet asked (a second instance too) and asks it once one appears; this is the app's own quit, the same code as its tray Exit, and no quit of the app saves cookies it set in its last ~30 s; then waits up to 150 s from the last yes (so about 60 + 150 s at most, plus up to 5 s for each window a late ask queries), since the app's own quit can take ~100 s and its crash reporter outlives it; aborts without force-closing if it is still running, and when what is left is only a windowless helper of an app that agreed to quit (none of the processes the quit reached, nothing started during the wait, and each one an Electron helper by its `--type=` switch), or a later instance refused after the first had quit, it reopens the app on its old login first; run from a session the app started, whose quit could end the run, it stops before asking; it sees this through the run's parent processes, and says so when it cannot fully open one; a parent it cannot open even to read its start time ends the check silently), switch, then reopen the installed app (the Squirrel `claude.exe` the Start-menu shortcut runs, else `Update.exe --processStart claude.exe`, else the MSIX package). A label with no seat folder (a typo), a short 8.3 name of another seat's folder (also refused by --capture), or a seat whose snapshot holds another account, is refused before the app is asked to quit, so the app keeps running (a seat folder staged for a first sign-in is a valid seat, and closes the app like any other); the app running in another Windows session also stops the switch before anything is asked; a switch refused after the app closed reopens it on its old login. Every running process of the installed app is asked to quit (a second instance with its own data folder too), and only the default instance is reopened. If the switch stood but the app could not be reopened it says so and exits 3. The app is started without the calling Claude session's environment: for every `CLAUDE_CODE_*`, `MERGE_PR_*` and `CODEX_COMPANION_*` variable, and `CLAUDECODE`, `AI_AGENT`, `CLAUDE_PID`, `CLAUDE_EFFORT`, `TRACEPARENT`, `TRACESTATE`, `CLAUDE_PLUGIN_DATA`, `CLAUDE_CONFIG_DIR`, `PR_REVIEW_CHILD`, `ORCHESTRATOR_SESSION`, `SHELL`, `GIT_EDITOR`, `TMPDIR`, `TMPPREFIX` and the rotate proxy's `ANTHROPIC_BASE_URL`, it gets what a Start-menu launch would: the user-scope value, else the machine-scope one, else nothing, including for a name the calling process does not have. `CLAUDE_CODE_ENTRYPOINT` is always dropped. So a relaunch from a terminal session cannot switch the app subagent guard off, and settings persisted at user or machine scope survive. `CLAUDE_CODE_OAUTH_TOKEN` follows the same rule, so the app gets the user-scope token `claude-cli-account` persists for the active CLI seat (or a machine-scope one), exactly as on a Start-menu launch. Every other variable passes through, `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` included. Tests: `test-app-relaunch.ps1` |
| `claude-account --rotate [label]` | Cycle to the next profile (or switch straight to `<label>`) |
| `claude-account --capture <label>` | Save the CURRENT app login as profile `<label>` |
| `claude-account --list` / `--help` | List profiles / print help |

Aliases: `--toggle`/`--swap`/`--next` = `--rotate`; `--use`/`--to` = `--switch`;
`--save`/`--add` = `--capture`. Unknown verbs now **error** (they used to silently print
status — that's why `-rotate`/`-toggle`, the *CLI* rotator's verbs, appeared to do nothing here).

**Every seat is pinned to its account** (`owner-uuid.txt`, written at `--capture`). A capture
refuses to run while the app's current login is already pinned to a *different* seat — you must
actually log into the target account first, otherwise the "new" seat would be a duplicate of the
old one and switching to it would silently land on the same account (how a bogus seat E briefly
shadowed c, 2026-07-07). A switch
refuses to apply a seat whose snapshot holds a different account, and the leaving login is
re-captured into the seat that *actually* matches it (by account UUID) — never into whatever
`.active` claims. **Habit rule:** switch accounts only via `claude-account`, not the app's own
Settings → Log out; if you do log in manually, quit and `--capture <label>` it right away.

After a successful `--switch`/`--rotate` it first runs `app-seat-mirror.py`, which copies the sessions the seat
you left was showing (and the new seat lacks) into the new seat, so the app shows nearly the same list after the switch.
It does not carry: records in the shape the history sync writes for terminal-only sessions (unless pinned, or a real un-archived record on the seat you left names one as its parent or chain root: it is then carried), sessions the new seat has
archived (if the history sync runs next, it un-archives them on every seat if they were un-archived since its last run, otherwise they
stay archived), sessions with no session id, sessions whose copy fails or that wait for a parent whose copy failed (printed), a
session whose damaged record on the new seat still names its session id (a damaged record that names none does not stop a copy),
or anything at all when the new seat's folder or a record there can't be listed or opened (a folder that does not exist, or a
plain file in its place, does not count).
The carry waits up to 3 min for a running history sync (scheduled, hook or manual), then is skipped; the sync that follows is then skipped too if that lock is
still held. The carry is also skipped if the Claude app was reopened during the switch (checked again once the lock is taken), or, with its message printed, if checking for the app fails. A session you deleted on the new seat is copied back at the next switch into it from a seat that still has it
(known limitation; tracked: #90);
then it runs `sync-app-history.ps1` (below), so the account you land on shows your app sessions (the sync adds a record in the shape it writes for terminal-only sessions only for a pin it has resolved, or when a real record on any seat, archived or not, names it as a parent or chain root; see the sync's header and its FAMILIES section). It also **re-captures the login you're
leaving** first, so returning to a seat later doesn't force a re-sign-in — snapshots stay fresh.
(The very first switch into each seat after this still signs in once, to replace the old stale
snapshot; from then on it sticks.) Then reopen the app.

**Seat keep-alive** (`claude-app-seat-keepalive.ps1`, scheduled task `Claude app-seat keepalive`,
every 6 h, hidden). Refreshes the OAuth tokens inside every IDLE seat snapshot every 2 days (never the
live seat), and logs `DEAD` for a seat whose refresh chain has already expired, i.e. the seat that will
say "Sign in again" on its next switch-in. `-Status` / `-DryRun` / `-SelfTest`; log
`~\.claude-app-seats\.keepalive-log.txt`. It shares `.seat-write.lock` with `claude-account`, so a
switch/capture waits for it (up to 90 s). Each refresh replaces the seat's key, so the script first copies
the seat's `config.json` to `.keepalive-backups\<seat>\` (one copy per seat; older dated copies there are left alone) and saves each new key as soon
as its reply arrives; `SAVE FAILED` in the log means a new key did not reach `config.json`, and says what
to do. A reply lost on the network after the server replaced the key still costs one sign-in. Why it exists, and what it does NOT fix: the header of
`claude-app-seat-keepalive.ps1`.

## Sidebar pins follow you across seats

When you switch app seats (`claude-account --switch <seat>`, `--rotate`, the dashboard's button), the sessions you pinned or unpinned on the
seat you leave are pinned or unpinned on the seat you enter. This part is about the pins; groups sync only with `sidebarGroups` on (*Sidebar groups follow you across seats*).

**What syncs and when.** At the switch, with the app closed and the seat lock held, the rotator reads the seat being left (its edits since
you entered it), merges them into one global pin intent per session, and builds the entered seat's pin list in a *staging copy* of that
seat's two sidebar databases. The app keeps the pin list in three places and all three are written: IndexedDB
(`store:pin-state:dframe-starred-code`), Local Storage (`LSS-persisted.starred-local-code-sessions`) and
`%APPDATA%\Claude\claude_desktop_config.json` (`preferences.epitaxyPrefs`, shared by every seat). Session ids differ per seat (the history sync
gives every copy a new one), so pins are matched through `cliSessionId`; a pin goes on the newest unarchived copy the seat has, or the newest archived one if the seat has no unarchived copy.
Only the staging copy is ever written; the seat's own stash is never modified, and on any failure the stash's own pair goes in, as before.
The result is the last line of the switch output, which the dashboard shows: `Sidebar: synced N pins.`, `Sidebar: nothing to sync.` or
`Sidebar: partial (<reason>)` (the pins were installed but the shared config was refused or could not be updated, so no baseline is written for
this activation and its departure is not read as your edits) or `Sidebar: skipped (<reason>)`. The note is cut at 80 characters (the full reason is in `report.txt`)
and carries no report path (the dashboard shows only 200 characters of the line; a skip or partial reason may still quote an OS error text): the report path is printed on an
indented `sidebar report:` line just before it, and a note that needs attention goes FIRST on the last line. When a departure could not be read the line says so first: `Sidebar: edits on D not synced; <rest of the note>`, or `Sidebar: group edits on D not synced; <rest of the note>` when only group edits were dropped (the notice comes first and has no path; the report path is on the indented `sidebar report:` line above it).

**Where things are** (under `~\.claude-app-seats`): `.sidebar-sync-state.json` (the global intent: version 2, `pins`, and per seat the last departure
merged or dismissed, `{dep, base, observed}`), per seat `sidebar-baseline.json` (its pins as installed, with the creation time of the databases just installed;
written once, after the install) and `sidebar-departure.json` (ONE marker per seat, replaced every time you leave it),
`.sidebar-sync-work\<gen>\` (one generation per switch, named `<stamp>-<pid/random>`, allocated under the seat lock; the staging copy, which is removed again on every exit the script itself takes (a hard kill can leave it) (only the two database folders; the small files stay), `report.txt`, `verify.txt`, `decision.json` (the stage's `{target, gen, not_synced, dismissed}`, and with `sidebarGroups` on also `groups_redo` when group edits were dropped, written atomically just BEFORE it commits the state, so a stage killed at its 60 s limit or crashing anywhere from the commit on still leaves the not-synced seats for the rotator's note; a write that fails is reported on stderr), and `dropped-pending.json`: written by the verify whenever it finds pins the app dropped at launch (before it waits for the seat lock), `{target, baseline_gen, created, dropped}`, honoured at a departure only for the same target + baseline gen + creation times, and carried across a stash-install lineage continuation; removed with its generation directory; newest 10 kept) and
`.sidebar-sync-backups\<gen>\` (the config as it was before the rotator replaced it; newest 10 kept).

**How long the sidebar step takes (#92).** `.sidebar-record-index.json` keeps what the step read from each chat record, with the record's size and write time, so a
switch opens only the records that changed. It is saved every 5 seconds and after each account, so a step stopped at its 60 s limit does not start from zero the next time. It holds chat titles, like the records
themselves. A missing or damaged index never gives a wrong result, but every record is read again: with many thousands of records the next few switches can
be cut off at the limit, without syncing pins, until the index is filled. `--reset` deletes it too. The target seat's own pin databases are read first, then all records, then the other seats' pin databases. `timings.txt` in the switch's
`.sidebar-sync-work\<gen>\` has one line per finished part of the step: how long it took, how much of that was processor time, and the time since the start. After a
step that was cut off, the part it was in is the one after the last line. The dry run and the check after launch read every record and use no index.

**If all pins disappear (#93).** Two empty stores can mean a reset as well as a deliberate unpin-all.
When more than one distinct pin was expected (after subtracting known launch drops), the sync holds the mapped removals
instead of spreading them. This is not a cap: partial removals and unpinning a lone last pin still work normally.
The switch says `edits on <seat> not synced` and points to `report.txt`. If this was a reset, do nothing:
the retained pins return as you re-enter seats with matching copies.

If you intentionally removed all those pins, **after a successful switch and before the next switch**, use the seat you
left and the exact generation printed in the report, for example:
`py -3 -I windows\sidebar-sync.py --confirm-unpin-all C --gen 20261215-120000-abcd`.
Confirmation changes only global intent, once, under the seat, sync and history locks. It does not edit the running app;
the removals apply when each seat is next entered. A hold (`held_unpin` on that departure in the state file) is not a
standing permission. A newer stage discards it. Older departures are never offered for confirmation; changed evidence,
a missing install or a different active account also prevent confirmation. If refused, check the pins and redo the edit if needed.

**No first-switch scan.** Pins spread as each seat is entered: the first stage that reads a seat merges that seat's edits into the global intent, so a
pin made on a seat reaches the others one switch at a time. Nothing scans every seat up front.
**First-visit prerequisite.** A seat's edits are read at its departure against the baseline written when it was entered, and a seat that has never been
entered through a switch has no baseline, so its first departure reads nothing. On a fresh setup, switch to another seat and back once before relying on
(or testing) a pin made on the first one; `windows\journey-sidebar-sync.ps1` does this itself (its step 0) and checks the baseline before it asks you
to pin anything. **Start the journey with the app on its `-From` seat** (default C): step 0 switches to `-To` and back, and a switch to the seat the app is
already on swaps nothing and writes no baseline.

**The stash pair comes first.** The stage's very first step writes the stash pair's own baseline, its config outcome (`config-stash.json`) and
`stash-result.json`, before anything that can wait, skip or run long. A stage that is skipped, times out or is killed still leaves the entered seat
with its baseline, so what you change there is read at its departure, instead of being forfeited and then reversed at the next entry, **but only when it
had already published usable stash metadata** (`stash-result.json` naming this switch, and `baseline-stash.json`) **and the installed pair's config matches
or is committed**. A stage that left no usable files (killed before it wrote them), or whose config outcome is refused or failed, establishes no baseline;
`windows\test-app-relaunch.ps1` covers that no-baseline case (that seat's next departure then has no baseline to compare against and contributes nothing). When the entered seat's pending
marker belongs to the baseline already on disk AND the stage accepted that marker against the installed stash (`marker_ok` in `stash-result.json`: not recreated,
its manifests not newer than the stash's), the stash install continues that lineage (every field of that baseline kept and `created` renewed, except the verifier's `dropped` / `dropped_created`, which follow the state
file: consumed when the marker was merged, otherwise kept for the new activation minus any pin the installed stash already holds, which returns to `pins`; see *The check after launch*); otherwise the stage's own `baseline-stash.json` is used.

**Departure evidence.** Leaving a seat writes its marker `{dep, at, baseline, created}` after a good re-capture: the baseline file of that seat verbatim and
the creation time of the live databases. A marker has three forms: **full** `{dep, at, baseline, created}`; **started** `{dep}` (written before the mirror, so a crash mid-mirror means "no merge"); **dismissed** `{dep, dismissed: true}` (dropped on purpose, silent). A *started* marker (no `baseline` key at all) that the stage finds later is a departure that was started and never completed: the seat is listed in `not_synced` ("its departure was started but not completed"), and the rotator also reports it at once when the full marker could not be written or the re-capture failed. A marker the rotator *dismissed* on purpose (a seat with no baseline and no live sidebar databases at the departure, or the repair-path dismissal) carries `dismissed: true` and stays silent; a seat that does have a baseline (its file, or a record in the state; a state file that exists but cannot be read counts as a record) and has no live databases keeps the *started* marker and is reported (in that switch's note and `report.txt`, and once more by the next switch's stage). A past dismissal creates a state record `{dep}` for the seat, so a LATER departure of that seat with no live databases is reported rather than dismissed: on purpose, never a silent loss. If the dismissed marker itself cannot be written, the started marker is removed (no baseline, nothing to merge); a full marker with `baseline: null` is a first departure, as before.
The stage merges a marker once, by its `dep`, and the state records that; the state is written by Python in one atomic replace after the decision and
BEFORE any staged copy is built, so a stage that is killed afterwards cannot make the next stage merge the same marker again. A marker whose baseline is
not the lineage already merged is checked against its own pins; an invalid one (databases recreated, no baseline, config refused at entry) is dismissed and reported. A FIRST departure with no baseline yet is dismissed without a warning; the stage lists such seats in `result.json` under `dismissed` (and the unreadable ones under `not_synced`), which the rotator reads when it words the note after a failed install.
If the started marker cannot be written, the seat is not mirrored at all: its stash and its old marker stay as they were, and the line says
`edits on <seat> not synced`. Pending markers are applied in the order of `at`, not seat name. The rotator does not write the sidebar state file (the Python stage commits it). **What it deletes** (the deletions and overwrites found by reading the script's and the stage's calls; a guide, not a proof that there is no other): (1) the **re-capture** of the departing seat, which happens when the app is on a captured seat that is left (not for the seat switched to; not when a failed-install record exists) and the started departure marker could be written (a seat without an owner-uuid.txt is also re-captured, but gets no marker): `Mirror-Dir` (`robocopy /MIR`) copies the live login folders over that seat's stash, so stash files that are no longer live are removed from it, and at the same time the seat's saved login file (`config.json`, `Copy-Item -Force`) and `meta.txt` are overwritten with the live ones (`--capture` uses a merging copy, `robocopy /E`, which overwrites same-named files in an existing seat of that label but removes nothing); (2) the departure marker it replaced on a refusal before the re-capture (`Undo-DepartureMarker`; it restores the old one, or removes the started one); (3) the started marker of a seat whose `dismissed` marker could not be written (no baseline means nothing to merge, so no marker is the same as dismissed); (4) the two staged database folders of a switch's own generation (`Remove-StagedSidebarCopies`, on every exit the script itself takes); (5) generations beyond the newest 10 under `.sidebar-sync-work` and `.sidebar-sync-backups` (`Remove-OldGens`), and swap backups beyond the newest 10 (never one the cleared failed-install record named in that run); an unused swap-backup folder of a refused switch (`Remove-EmptySwapBackup`); (6) in `Install-SidebarPair`: a stale `<dir>.new` left by an earlier run (`Remove-DirStrict`), its own `.new` copies, and, when an install fails, the folders it placed itself (`Remove-SidebarDirs` removes only folders recorded as created by that switch); (7) the failed-install record `.install-failed.json`: after a complete install, with `--clear-install-failed --yes`, and when a refused switch put everything back and no record existed before it wrote its own ahead (`Restore-InstallSentinel` removes it; if one existed, that one is written back); (8) the lock files (`.seat-write.lock` and the like), which delete themselves when the handle is released (`DeleteOnClose`). Among the files overwritten (old versions backed up first where noted): the shared `claude_desktop_config.json` (copied under `.sidebar-sync-backups` first), the departing seat's stash login file and `meta.txt` (item 1; not backed up, the live profile is the source), and, on a switch, the login files copied into the live profile after the old ones were backed up. The Python side deletes its own files: in a generation folder, staged files, `.tmp` leftovers and stale results of an earlier attempt in the same generation (`config.json`, `baseline.json`, `baseline-stash.json`, and the half-staged database folders when a stage is refused); its scratch folders in `%TEMP%` (`sidebar-dry-`, `sidebar-verify-`, `sidebar-journey-`); and the lock files it creates. On explicit command, `--forget` removes one seat's baseline and marker, and `--reset` every baseline and marker and the state file (both unlink files inside the seat folders). The state file and the baselines are replaced atomically, and it never touches the stashes' login folders or the app profile. It writes the departing seat's marker (started first, full after the re-capture) before anything is moved. A refusal because the leaving login file could not be saved (before the re-capture) puts the old marker back (or removes the started one); a refusal or failure AFTER the re-capture and the stage keeps the new marker, because the committed state references its `dep`; the seat's next departure replaces it.

**Known limits** (what the marker design does not close; each fails closed or is reported EXCEPT *A drop the check never saw* below, which is silent: when the check never ran, was superseded, or the app did not start, nothing says so (only a check that ran and found differences, or failed, is shown on the next switch), and outside the full-wipe check the pin simply counts as an unpin at the next departure, unless a store was already read cleanly before the check ended: the drop seen in it is still recorded in `dropped-pending.json` (unless the seat has no readable baseline or the record cannot be written, and the line then says `not recorded: <reason>`); if the departure was already merged it cannot help):
- *Two visits, one delta.* A seat left, entered again on its own stash, and left again before a stage merged the first departure has one marker, the
  newer; the two visits are merged as one delta at the later timestamp. The rotator says so on the last line (`edits on <seat> from two visits merged; check
  its pins`). Keeping every visit apart would need per-visit records, which the design rules out.
- *An invalid departure is not synced.* A departure whose databases were recreated, with no baseline, or whose config was refused at entry, contributes nothing and
  is reported (unchanged policy). Recreation is detected from creation times and the manifest number: a recreation inside about 15 s can go undetected (name tunneling; the full-wipe check above still applies).
- *Re-pin and unpin after an app drop.* After a pin the app dropped at launch, re-pinning and then unpinning it again before leaving the seat is not carried over (the drop hides the session for that visit).
- *A kill between the rename and the baseline write* (inside one switch) loses the edits of that one activation.
- *An unmerged marker, the same seat entered again, then an invalid departure* loses the edits of the first activation. It takes two failed stages around one
  seat plus an invalid departure.
- *A drop the check never saw.* The check that takes an app-dropped pin out of the baseline only helps when it completed for that activation. If it did not (the
  app was opened more than 30 minutes after a plain `--switch`, the seat was left within about 75 s, python was missing, the snapshot was unreadable, or the seat lock
  stayed busy for 90 s), outside the full-wipe check, a pin the app dropped still counts as your unpin at the next departure unless `dropped-pending.json` holds it: the check records the dropped set there BEFORE it waits for the lock, so a busy lock usually no longer turns a drop into an unpin, and neither does an early ending (superseded, could not check, or the busy lock at a re-copy) once a store was already read cleanly: the drop seen in that store is still recorded in `dropped-pending.json` (unless the seat has no readable baseline or the record cannot be written, and the line then says `not recorded: <reason>`; if the departure was already merged it cannot help; no baseline is written then). The check's own copy of the live databases is taken under the seat lock too, retried for up to 90 s (a keep-alive, a capture or an aborted `--relaunch` can hold it without replacing the install; each miss re-runs the supersession check, and only a real reason ends the check as superseded); if the lock stays busy for the whole 90 s the check ends as `could not check: the seat lock stayed busy for 90 s when the live databases were to be copied` (shown as `last check failed`), and a pin the app dropped then counts as an unpin. The exception to the record is a departure of that very activation that was already merged before the verify got the lock: `verify.txt` then ends the line with `; the departure was merged (the dropped set was recorded beforehand only if this check reached it first; if pins are missing, re-pin them)` in place of `; recorded in dropped-pending.json for the next departure` (for the busy lock it reads `missing after launch: <ids> (baseline not narrowed: <why>; the departure was merged (the dropped set was recorded beforehand only if this check reached it first; if pins are missing, re-pin them))`). A switch started while the check is copying may wait for the copy to finish (the check runs at Idle priority; accepted). A `--relaunch` that holds the lock while it is still closing the app has written no marker or `install.json` yet, so it counts as busy and the check may say it could not check (accepted). When the seat lock goes busy at a re-copy of one store after another store was read cleanly, the drops already seen are still recorded in `dropped-pending.json`, and the ending line adds `; dropped <id (store), ...> recorded in dropped-pending.json` (per-id store attribution), saved whenever the seat has a baseline, even if a later switch changed the live creation times (the record is matched against the departure marker's `created`, so a record that never matches is harmless); with no readable baseline it says `not recorded: the seat has no readable baseline`, and when the write fails `not recorded: could not be written (<err>)` (the same reasons appear on the `baseline not narrowed` lines as `the dropped set was not recorded: <reason>`); the record is saved first, then the merged look is made; when the marker of this activation is already merged the clause adds the `the departure was merged (...; if pins are missing, re-pin them)` caveat, whether or not the save worked. A marker with no usable `dep` never counts as merged. Silent cases: no check was started (no `install.json`), the check is still pending (no `verify.txt` yet, or one without a `differences=` line), `superseded` (the app is no longer on the seat's login from this switch, a later switch rewrote the seat's baseline, or a later activation of the seat took it over: see *The check after launch*), `the app did not start`, a clean check, and a check
  that was already reported once. Not silent: a check that ran shows `last check: N differences` (N > 0) or `last check failed` on the NEXT switch's last line (once), and the
  detail stays in `verify.txt` and `report.txt`. `last check failed` covers: could not check at all (including the live databases having been recreated after this install and an unreadable baseline or live login, unless a later switch took the seat over; and a verify.txt that could not be written, not even directly: that one leaves NO `verify.txt` and reads as pending), and a check that did NOT READ every store (Local Storage, IndexedDB or the config torn,
  unreadable or failed to copy even after the retries), or, with groups on, could not finish its group half or found every group (or every membership) gone and something the switch had delivered among what is missing: it is written as `differences=-` and `incomplete`, never as `differences=0`, and the journey does not accept it.
- *An unpin made within about 75 s of launch* is taken as an app drop: it is not spread, the pin comes back at the seat's next entry, and the check reports it
  (`missing after launch, not treated as unpins`).

**Whole-or-nothing install.** Each sidebar database dir (staged or the seat's own) is mirrored into an empty `<dir>.new` sibling, its file set is checked
against the source exactly, and only then renamed into place; a staged file cannot survive a fallback to the stash, and the baseline is valid only after
that check passed; the baseline is written only after it. Before anything is moved, a target that has an owner must show a readable `config.json` with that account's uuid, or the switch is refused. After the install, the live login must be that account's, or the switch fails
(the previous login is in `.swap-backups\<gen>`). The login files (`config.json` and friends) are copied with errors stopping the switch. The stage child is started at BelowNormal priority (at Idle, other idle work such as test runs pushed it past its 60 s and the sync was skipped) and the verify child at Idle; the app itself is launched as before. A refused switch reopens the old login
through the same history-locked launch as a successful one.

**Baseline order.** The stage reports an explicit config outcome for the pair that is installed (`match`, `prepared` or `refused: <why>`). The rotator
settles the config (commits it when `prepared`), and only when the outcome is `match` or committed writes the target's baseline, once, atomically.
Until then the old baseline stays; its `created` no longer matches the new databases, so an interruption (or a refused config) at any point means
whatever the app reconciles at launch is never read as your edits at the next departure.

**One lock.** `--switch <seat> --relaunch` takes the seat lock before the app is closed and keeps it through the switch and the wait for the
app to start (the history sync runs inside it too); a switch waiting behind it re-checks that the app is closed and that the target's login is
the right account before it touches anything. Before it launches the app, `--relaunch` also takes the history sync's own lock (`.sync-history.lock`, waiting up to 30 s) and holds it until the app
is detected; if a sync still holds it, the app is not opened under it: the last line says `reopening deferred: history sync busy` and the exit code is 3.
`--capture` does its own app-closed, live-account and duplicate-owner checks inside its lock for the
same reason. Under `--relaunch` the history sync runs `-Quiet` (it skips at once if another run holds its lock; the scheduled task covers it) and the
box heartbeat is started after the app is up and the lock is released, off the critical path: the `Claude app-seat heartbeat` scheduled task when it
exists, else the publisher detached with its output in `.app-seat-publish.out`. A plain `--switch` publishes synchronously, as before.

**The check after launch.** After every switch that wrote a baseline a detached `sidebar-sync.py --verify` waits for the app to start (up to 30 min),
waits 75 s, and compares the three pin stores with the pins it installed. It reports (`verify.txt`; the next switch's last line shows `last check: N differences` when N > 0 and `last check failed` when it could not check,
and says nothing for a clean check, one that is still pending (no `verify.txt`, or one without its `differences=` line yet: it is written through a temp file and a replace; if that fails the real text is written directly, and failing that a `could not check` text, as far as the disk allows), one that was superseded (any of the causes below) and one whose app did not start; it is shown once (the generation is marked `reported` when its last line is built) and never repeated; only the newest earlier switch that started a check
counts, never an older one). Its writes: whenever an installed pin is missing from Local Storage or IndexedDB (the app dropped it at launch), it records the dropped set in `<gen>\dropped-pending.json` (through a temp file and a replace, before it waits for the seat lock) and, when it can, takes that pin
out of the seat's baseline (`pins`, and `dropped` records it), under the seat lock (waited for up to 90 s) and only while this install is still the live one, so the next departure does
not read the drop as your unpin (the departure merge subtracts `dropped` from what it compares against, but only at the departure of the activation that produced the drop: `dropped_created` holds
that install's database creation times, so a later activation of the same lineage does not swallow a pin you re-pinned and then really unpinned). When a stash install continues the lineage, the rotator reads the state file: if the marker that carries the baseline was merged, the drop is consumed and `dropped` goes; if not (stage skipped, killed or unknown), `dropped` stays, minus any id the installed stash already holds (re-pinned: those return to `pins`), and `dropped_created` becomes the new activation's creation times; both go when nothing is left; a matching `dropped-pending.json` is folded in the same way: its ids join `dropped` and leave `pins`); it names the pin in `verify.txt` and `report.txt`
as `missing after launch, not treated as unpins: <ids>` (followed by `recorded in dropped-pending.json for the next departure; the baseline was also narrowed`). When the baseline cannot be narrowed (the seat lock stayed busy for 90 s, this install is no longer the live one, or the baseline is unreadable) the line reads `missing after launch: <ids> (baseline not narrowed: <why>; recorded in dropped-pending.json for the next departure)`, or, when the marker of this very activation was already merged in the state before the check got here (the record can no longer help), `missing after launch: <ids> (baseline not narrowed: <why>; the departure was merged (the dropped set was recorded beforehand only if this check reached it first; if pins are missing, re-pin them))`; when the record cannot be saved the line says why instead of staying silent: `; the dropped set was not recorded: no readable baseline` (also `the baseline has no gen`, or `could not be written (<err>)`), and a baseline that was narrowed anyway reads `(baseline narrowed; the dropped set was not recorded: <reason>)`. A store whose copy is torn (the app was mid-write), does not read (a missing table, a bad block) or whose copy failed is copied again up to twice; if it is still not read (the config is retried twice the same way) the line says `could not read (<why>)`, it is not counted as a difference and is never used as evidence of a drop, and the whole check is incomplete (see Known limits). Databases recreated after this install while the login and the baseline are still this install's (the live creation times differ from the install's) are a FAILED check (`could not check (the live databases were recreated after this install)`, `differences=-`), not a superseded one: the app recreating a store is the failure the check exists for. Whatever escapes the check still leaves a `verify.txt` (`could not check`). Generations are ordered by creation time, not by name (the names come from the local clock). It never creates a baseline; when the lock stays busy or the install is no longer the live one the baseline is not written (the line says `baseline not narrowed`), but the pending record still is.
It compares against the install record `<gen>\install.json` (this switch's gen, the installed pair's pins, the databases' creation times), not the baseline, whose gen and
pins can belong to an older lineage that a stash-pair install continued; it is `superseded` (nothing further compared, no baseline written, silent at the next switch; a drop already seen in a store that was read cleanly is still recorded in `dropped-pending.json` (unless the seat has no readable baseline or the record cannot be written, and the line then says `not recorded: <reason>`; if the departure was already merged it cannot help), and the line says so) in exactly three cases, each with its own line in `verify.txt` (the check also copies the live databases under the seat lock, retrying a busy lock for up to 90 s; it ends early with whatever the supersession check reports (superseded or could not check); after 90 s with no such reason, as superseded when a later activation exists, else `could not check`): the app is no longer on the seat's login from this switch (the login is read up to 3 times, 1 s apart, before that is concluded: a login that stays unreadable is NOT this case); a later switch rewrote the seat's baseline; or a creation-time difference, an unreadable baseline/live state or an unreadable live login is found while a LATER ACTIVATION of this seat exists (`superseded: a later switch took this seat over (<gen>)`): a newer generation (creation time, then name) whose `install.json` names this seat, or a `sidebar-departure.json` of this seat whose `dep` names a newer generation (a switch away started). A later switch that refused before it re-captured the seat (its marker is put back), one that was aborted before any marker, or one into another seat leaves neither and does not count; a refusal AFTER the re-capture and the stage keeps its new marker, and that `dep` counts. Without a later activation these are `could not check` with `differences=-`, shown as `last check failed`: the live databases' creation times differ from the install's while the login and the baseline are still this install's (recreated after this install); the baseline (read 3 times, 1 s apart) or the live state could not be read (`baseline or live state unreadable: <why>`); the live login could not be read after the 3 tries. The same look is repeated before every re-copy of a torn store and once more just before the result is written; a config that is readable but lacks the pin key is a real difference, not an unread store.

**Limits you can run into.**
- *Reach.* A pin can only go on a session the entered seat already has a record for. The report names the rest (`no copy on <seat>`: pinned once
  this seat has a copy); the history sync runs after the stage, so a session started since its last run arrives a switch later.
- *Revert risk.* If the app drops a pin at launch (the check shows `DIFFERS`), the check keeps the drop out of the baseline, so it is not read as an unpin
  and does not spread (see Known limits for when the check does not complete). Pins survived a relaunch in the 2026-11-24 test; a pin made within 75 s of
  launch can show up as a difference too.
- *Edits that cannot be trusted are not synced.* A seat whose sidebar databases were recreated (or whose baseline is missing)
  contributes nothing; the report says `edits made on D were not synced: redo them` (group edits are redone on another seat, see *Sidebar groups*). Nothing is ever invented from an old stash, so an old
  stash cannot resurrect a pin you removed. Recreation is detected from the folders' creation times and the manifest number; Windows' name tunneling can hand a quickly recreated folder
  its old creation time, so a recreation inside about 15 s may go undetected (see the full-wipe check above; partial losses and single pins are still exposed).
- *Unreadable seats* (for example a seat whose pin state is not a plain one-byte string) are skipped and reported, never written.
- Same-seat `--switch X` when X is already the live login now swaps nothing (it used to reload the older stash over the live profile, losing
  everything since it was captured), unless an earlier install failed (next bullet: it then installs the seat copy in full). The history sync, the heartbeat publish and `.active` still run, so `--rotate` still advances.
- *A switch that cannot save the leaving seat* stops before moving the live login or merging pin edits. It copies the replacement into
  a temporary folder first, verifies the login-folder copies, then publishes the complete stash by rename. A failed copy leaves the old
  stash and departure marker untouched. If interrupted between the two stash renames, retry the switch: it restores the previous saved
  seat under the seat lock before checking accounts. This does not roll back a failed **live** install. Recovery checks that the directories
  are the ones recorded before the rename and that the copy it will keep still has the recorded file names and sizes. An occupied seat path
  alone is not proof of publication. If either check fails or the record is unreadable, the switch refuses and tells you where the copies are;
  don't delete them. Unrecognized entries directly inside `.recapture-work` also stop recovery without being removed.
- When a departure's sidebar folder creation times no longer match its saved baseline, the old saved pair is moved into
  `.sidebar-sync-backups\<gen>\before-recreation` before it could be lost. This keeps only the old two sidebar folders, not another login
  copy, and uses the same ten-generation retention as the shared-config backups. No older copy is reinstalled automatically. Windows can
  reuse a folder creation time, so a reset detectable only by the manifest number still skips pin merge but does not trigger this backup.
- *A failed install* leaves the live profile incomplete or foreign, and so does a switch that is killed or crashes after its move-aside. The switch therefore WRITES AHEAD:
  after the login-file backups and immediately before the first folder is moved aside it writes `~/.claude-app-seats\.install-failed.json` (state `in-progress`, seat, leaving seat, gen,
  backup, attempts, time); if that cannot be written it refuses ("Nothing was switched"). A detected failure (a login file or folder not copied in, folders not put back, the
  live login not the seat's account after the install) sets state `failed` before it exits 1. A refusal after which everything was put back restores the sentinel to what it was before
  (none: removed). Login folders are **renamed atomically** (`[System.IO.Directory]::Move`, never `Move-Item`: PowerShell 7 falls back to copy-and-delete file by file when a folder rename fails, and stops at the first locked file): a folder is moved whole or not at all (a locked file inside, or a different volume, makes the rename throw with nothing moved), so after a refused or failed switch every login folder is either still live or whole in one of the swap backups. A seat folder on a different drive from `%APPDATA%` therefore cannot switch: it is a clean refusal. A refused switch that put everything back and holds no sub-folder in its backup (only login-file copies, whose originals are still live) removes that backup folder again, so refusals never crowd real backups out of the newest 10; one whose put-back did not complete keeps it (the `failed` state, app not reopened, see *Failed install* below). A complete install removes the failed-install record (`.install-failed.json`); its backup is kept like any other. However a switch ends (success, refusal, FAILED, error) the staged `Local Storage` and `IndexedDB` copies in its `.sidebar-sync-work\<gen>` folder are removed; `result.json`, `decision.json`, `report.txt`, the baseline, config and install files stay. When it repairs an earlier failed install, the success line reads `Backup of what was live in this switch: <bk>` and adds `(the failed install this switch repaired recorded these backups: <backups>)` (read from the record as it was before this switch wrote ahead), and the pruning of the newest 10 swap backups never removes those backups in the same run. A second failed attempt keeps the first `backup`, `leaving`, `recaptureFailed` and `uncaptured` and adds itself to `attempts` (`{gen, seat, backup}`, plus `state` and `at`). While the file exists (an unparsable one counts: fail closed): "already the live login" does not short-circuit any switch (the next switch
  installs the target's seat copy in full), the live profile is saved over NO seat's stash and no departure marker is written (the stashes are the good copies), pin changes made on
  the seat that was left are handed to the sync by the failed switch's stage (committed to the state, or the marker is still pending), so the seat entered gets them at its next switch in unless that sync reports them. The note says "redo" when ANY failed attempt's `result.json` (every gen in the sentinel's `attempts`, the first included: the stage that handled the leaving seat ran in the first one) lists the leaving seat as `not_synced` (unreadable departure) or `dismissed` (a first departure with no baseline: nothing to compare), or when none of those files could be read; otherwise it promises nothing: the visible note reads `Sidebar: skipped (install failed; pins from X: see report.txt)` (or `... redo pins made on X)`; when group edits of X were dropped too, `Sidebar: group edits on X not synced; install failed: see report.txt`, without `group` when its pins were lost as well), short enough to survive the 80-character cut with any seat name (a name is cut to 16 characters, 13 in the form with group edits, 10 each, or 7 in the two-seat `pending` form, when the repair path adds its own `edits on X not synced; redo pins on Y; see report.txt` (`pins from Y` when nothing says they must be redone; `edits on X not synced; see report.txt` when there is no Y to name), or, when group edits of Y were dropped, `edits on X, groups on Y not synced; see report.txt` (`edits on X, Y not synced` when its pins were lost too); when only the group log lacks X's last visit, `groups on X pending; groups on Y not synced; see report.txt` (`edits on Y` when its pins were lost, with or without group edits), or `group edits on X pending; see report.txt` when no edits of Y were lost; with short seat names the line is instead `edits on X not synced; ` or `group edits on X pending; ` followed by the whole first note, when that fits in 80 characters), and the long wording is in `report.txt`, `--capture` is refused, `--relaunch` does not reopen the app,
  and `--status` prints it. To repair: run `--switch <seat>` (a retry never deletes a live login folder: it renames the live ones whole into a fresh backup; the pruning of old backups beyond the newest 10 still happens). Someone who restored the login by hand
  runs `--clear-install-failed --yes`. WITHOUT `--yes` nothing is cleared (exit 1): it prints the facts below and `Not cleared. Clear this only after restoring the live profile by hand: once it is gone, the next switch to a different seat saves the live profile over the seat it is logged in as (if that login matches a captured seat). If you have not restored it, run --switch <seat> instead: it does not save a profile while this record exists. To clear: --clear-install-failed --yes`; with `--yes` it prints what it removes and then only `Cleared. The next switch to a different seat saves the live profile over the seat it is logged in as (if that login matches a captured seat).` With no record it says there is nothing to clear, with or without `--yes`. There is no block: a failed install never stops a later switch. The record is written BEFORE any folder moves, so its presence is a possibility, not proof: the next switch says `FAILED or was cut short and may have left the live profile incomplete` (`was cut short` for state `in-progress`), and `--capture` is refused with `REFUSED: an earlier install failed; capturing the live login could save a broken one` (`an earlier switch was cut short` for state `in-progress`). When both sidebar installs fail, the last-resort cleanup removes only the sidebar folders that switch created itself (its `.new` copies and any final folder it placed); a folder it did not create at a final path is left alone.
  Details: `leaving` is recorded only when that seat's re-capture succeeded (otherwise `recaptureFailed`, and the advice says its stash may be stale). An existing
  UNPARSABLE sentinel (read twice, 300 ms apart) is first copied to `.install-failed.json.unreadable-<gen>` (a name that is never reused: a counter is added when it exists, and `unreadableKept` records the exact name); if that copy cannot be made nothing is written and the write-ahead refuses ("Nothing was switched"); the new one records the original backup as unknown (`backupUnknown`, `unreadableKept`): it never calls this attempt's backup
  the old login, and a put-back refusal does not "restore" an unreadable record as empty. The seat ENTERED on the repair path gets no baseline, so its pending full departure marker, if the
  state has not merged it, is replaced by a dismissed one (`{dep, dismissed: true}`) only once the install is COMPLETE (a refusal or failure before that leaves it byte for byte as it was) and its report line reaches the last line and reported (`edits on X not synced`) instead of being replaced later and called "merged"; the
  "changes made on <leaving>" note is shown only when the seat entered is not the one that was left, or when group edits of that seat were dropped. The sentinel's removal after a complete install is retried once; if it stays, the last line says
  `Could not remove .install-failed.json: run --clear-install-failed --yes.`
  **Failed install** (what is printed). The record holds `state`, `seat`, `gen`, `backup`, `attempts[{gen, seat, backup}]`, `leaving`, `recaptureFailed`, `uncaptured`, `backupUnknown` and
  `unreadableKept`. The advice (console, `--status`, `--clear-install-failed`) is fixed wording plus those recorded values: `Failed attempts' backups, oldest first: <list>. Each login folder that was
  live is either still live or whole in one of them.`, then exactly one of `Seat <X> was re-captured before the first attempt.` / `The re-capture of seat <X> failed; its stash may be stale.` /
  `The live login matched no captured seat.` / (an earlier record was unreadable) `An earlier record was unreadable (kept as <file>); its backups are not listed.`, then `Run --switch <seat> to
  repair; details: --status.` and, for someone who restored by hand, `--clear-install-failed --yes`. (`--status` itself leaves out "details: --status".) The "either still live or whole in one of them" sentence is printed only for a record that was read; with `backupUnknown` it ends "or in a backup the unreadable record named", and a record that cannot be read at all says `The record could not be read; its backups are not known.` The dashboard's last line is only `Run --switch <seat> to repair; details: --status.` after the
  33-character `Switch failed, app NOT reopened. ` prefix (at most 200 characters with a 16-character seat name); the details are in `--status`. If the record cannot be written after a put-back
  that did not complete, the FAILED line says so and names the backup the folders not put back are whole in.
  Every error that ends a switch early (a statement-terminating error or a `throw`) is caught inside the switch, so the code after it always prints FAILED and exits 1, with or without
  `--relaunch` (the message is collapsed to one line and cut to about 60 characters). Before the install completed that means the in-progress sentinel stays (if the move-aside had begun)
  and the app is not reopened; AFTER the install completed (login and sidebar databases in, sentinel gone) the line is `Switched to seat X; <step> failed: <why>`, the post-install tail still runs (verify start, pruning, history sync,
  publish; each step on its own), the exit code is 1 at the very end, and `--relaunch` still reopens the app on the target and starts the heartbeat. The last line (200 characters shown) keeps the action text
  (the message and the `--clear-install-failed --yes` warning) whole and shortens the sidebar note to fit.
- *An EMPTY `owner-uuid.txt`* is not a legacy seat: a `--switch` to that seat is refused ("owner-uuid.txt is empty: ... re-capture the seat"), the seat keep-alive skips it with a log line, and in other seats it reads as no owner (it never aborts a switch). `--rotate` skips such a seat with one printed line, so the rotation is not stuck on a seat every switch would refuse; a leaving seat with an empty file is reported as having "an empty owner-uuid.txt" (not "no" one).
- *A leaving seat with no `owner-uuid.txt`* (captured before owner files existed) is still re-captured, but the sync does not read it: no departure marker is written, and
  the note and `report.txt` say `edits on X not synced: the seat has no owner-uuid.txt`.
- *A live login that is no captured seat* when you switch: nothing is re-captured, and no baseline is written for the seat you enter, so this visit's edits on it do not sync
  (`report.txt`: `edits made on seat X during this visit will not sync`). At that seat's next departure the old baseline no longer matches and the departure is dismissed with
  the generic reason `its sidebar databases were recreated since the last switch in`, which is wrong for this case (a known limit: the reason text is not specific).
- The detached children (the stage, the verify, the heartbeat publisher) start in a neutral folder (`%SystemRoot%`, else `%TEMP%`), not in the folder the switch was run from and not in the seat root. The reopened app starts in its launcher's own folder, and in the neutral folder only when that folder is missing.
- The shared `claude_desktop_config.json` is rewritten only if it round-trips byte for byte through JSON with 2-space indent, still has the
  SHA-256 the stage read, and the app is still closed; otherwise it is left alone and the report says why (retried at the next switch).

**Dry run** (works with the app open; reads the live seat from a snapshot copy, taken under `.seat-write.lock` for up to 5 s, and only when a live snapshot of the leaving seat is needed (the app is on a captured seat, not the target, and no stash is given); the lock is a transient file that is deleted when the handle closes on Windows; when a seat switch, capture or keep-alive holds it, it prints `a seat switch, capture or keep-alive holds the seat lock; try again` and exits 1). A history sync that is still running after 5 s is different: the dry run prints `dry run skipped: a history sync is running ...` and exits 0. It changes no pin state, baseline, marker, state file, config or app profile.
What it does write: temporary snapshot copies of the live databases in a temp folder (removed when it ends), and it may create, and leave behind, an empty
`.sync-history.lock` in the seat root (it takes that lock the way the history sync does, so no history write happens while it reads):
`py -3 -I windows\sidebar-sync.py --dry-run --target <seat>` prints the pin changes with titles, plus the skipped, no-copy, pinned-elsewhere and
not-synced lines. It is a preview, not a copy of every rotator rule: it covers only seats with an `owner-uuid.txt` (a seat the rotator knows only by its `meta.txt` is not mirrored), and it reports, in the rotator's order: (1) `--target` is resolved case-insensitively against the seat folders; an unknown target is an error (exit 1), a folder with no `owner-uuid.txt` prints `<seat> has no owner-uuid.txt; the dry run covers only seats with an owner` (exit 1), and one whose `owner-uuid.txt` exists but is empty prints `a switch to <seat> is refused: its owner-uuid.txt is empty (re-capture it)` (exit 1; the rotator refuses such a seat), and an unreadable one gets its own message (the rotator would refuse it too); `--leaving` gets the same distinction (exit 2); (2) a stash `config.json` whose `lastKnownAccountUuid` is NOT empty and names another account (compared case-insensitively) means the real switch is REFUSED, even when the target is the seat the app is on (the rotator's target check runs before its same-seat shortcut): `a switch to <seat> is refused: … (re-capture it)`, exit 1; (3) the target is the seat the app is on (decided from the live login only, never from `--leaving`): it stages nothing (a failed-install record cancels this); (4) a missing, unreadable or empty stash login is refused the same way; (5) with a failed-install record it says the next switch re-captures no seat and stages no sidebar changes, and exits 0 without reading any live database; (6) when the live login matches no seat with an owner (or the profile is signed out) it says the switch will stage nothing for it and exits 0, before any snapshot. `--leaving <seat>` is checked right after (1) (the target) and before (2) (the stash refusal), and exits 2 when it is not a seat with an owner (`--leaving <seat> is not a seat with an owner-uuid.txt ...`), when it is the target (`--leaving <seat> is the target ...`), or, for a seat other than the live one, when `--leaving-stash` is missing (`--leaving <seat> is not the live seat; add --leaving-stash to preview from its stash`).

**Reset steps** (a seat's sidebar got corrupted, or you want it to start clean): quit the app, then
`py -3 -I windows\sidebar-sync.py --forget <seat>` (drops that seat's baseline and its departure marker; its next departure
contributes nothing and its pins sync again after the next switch in). To forget everything, run `py -3 -I windows\sidebar-sync.py --reset` (app closed; it refuses
while a switch, capture or keep-alive holds the seat lock, or a sidebar stage or check holds the sync lock): it deletes every seat's baseline and departure marker, the record index, and the global state file last. The next
stage starts again from the entered seat's own pins and each seat's edits are merged as you leave it. Do not delete `.sidebar-sync-state.json` by hand: with the markers
left in place, every old departure is merged again.

Tests: `py -3 -I windows\test-sidebar-sync.py` (engine), `windows\test-app-relaunch.ps1` (the rotator's part, with a stub for python),
`windows\test-sidebar-sync-sandbox.py` (on synthetic seats built with the engine's own writer, nothing real is read, in a fresh directory under `C:\Dev\Temp\sidebar-sync-sandbox`), and the owner-run
`windows\journey-sidebar-sync.ps1` (closes and reopens the app; run it from a plain terminal).

## Sidebar groups follow you across seats (agent-dashboard #10, PR 2)

The pins above are PR 1. This adds the sidebar's **groups**: creating, renaming (case-only too), deleting and ordering a group, and which session sits in which group. They follow
you across app seats of one workspace (organisation); the seats may be on different accounts.

**It is a switch, per machine.** `rotator.local.json` key `"sidebarGroups"` (default `false`, shown in `rotator.local.example.json`). Off is exactly the pin sync: no group state is read or
written, a departure marker is acknowledged by the pin state alone. Turn it on on **one machine only**: the laptop and the desktop both run the rotator with app seats on the same accounts, and
two edit logs would each re-create the other's groups. With it on, the stage, the verify and `--dry-run --groups` carry `--groups` to `sidebar-sync.py`. The other machine's app edits still reach this one
through the server (they arrive as edits made elsewhere, below); group create, rename, delete and order cross accounts that way. Memberships of sessions only the other machine holds do not
(this machine has no record of them), so such a group arrives empty on the seats here.

**How it works.** Groups live in the app's `dframe-store` (Local Storage), per workspace scope `<account>/<org>`, and the app syncs that store with the server. At a seat's departure the sync compares the seat's store
with what was installed at its entry (the baseline, which now also holds the seat's groups and memberships) and turns the differences into **ops** in an edit log (`.sidebar-groups-state.json`: create, rename, move, order,
delete, ungroup, on canonical group ids). At a switch in, the target's stash gets the ops it has not had (per item only the newest op of the whole log counts; an op is never sent back to the seat that made it),
written into the same batch as the pins: the new `dframe-store`, the app's own plain pending marker `<account>/<org>` and the app's three-way base (the wire form of the stash scope before the ops). At launch the app merges
the staged store item by item into what the server holds: an item the sync did not touch keeps the server's newer value, a touched one uploads. A group is matched across seats by name ignoring case. **When two edits truly conflict, the seat being left wins** (owner decision 2026-12-13):
editing a group another seat deleted brings it back with the leaving seat's name and all its sessions (not one un-grouped on that seat of which only an older second copy is still in the group).

**What the sync touches.** Only the active workspace of the entered seat (`lastSidebarScopeKey`) per switch; other workspaces wait for a switch where theirs is active (reported). Only `code:local_` sessions it can map
through `cliSessionId`; `code:session_*`, `project:*` and any `code:local_` session with no record on that seat are left exactly as they are, and a group holding one is never deleted (reported). A session with no copy on the
target yet is **deferred** and gets its group at the first later switch that finds a copy. Section settings (collapsed, sort, ...) are never changed; the section list changes only for a delivered order op (and a created group's section is
copied from a neighbouring one), a delete, and a delivered rename (which renames the group's manual section too: the app keeps the two names equal). If the app already has its own upload pending on the target (a pending marker or base in its Local Storage) or the base would pass 99,000 UTF-16 code units (the app caps it at 100,000), the group part is skipped and reported; pins stage as before.

**The app's groups mirror.** The app keeps a second copy of every account's groups (`dframe-group-scopes`) in Local Storage and in the shared `claude_desktop_config.json`, and at launch adds every membership that copy still has to the live groups. An older copy, usually left by another seat's app, therefore undoes an un-grouping. So each switch with groups on also removes from it the memberships the target's own store no longer has, in that account's workspaces only (Local Storage only when a group edit is delivered). A workspace whose store has no memberships at all, or had none before this switch added some, looks like a wiped one: there it removes only what this switch itself un-grouped.

**After the launch** the verify (re-reading the live app at ~75 s and again ~3 minutes in) confirms each workspace: a difference on an item a delivered op touched is **disputed** (the app did not keep it; reported, not sent again; when everything vanished at once and something delivered is missing, the whole check is written as incomplete instead);
a difference on any other item is **picked up from elsewhere** (an edit made on the account elsewhere; it joins the seat's next departure); a difference that undoes an op this seat logged at its own last departure means that edit never reached
the server (**redo it**). Only a confirmed baseline can produce renames, deletes, un-groupings and order changes, with one exception: the first read of a workspace that has two or more groups (confirmed or not) also logs the group order **once**, when the log holds no order op for that workspace yet (so groups that first delivery creates get a place; on the first switch it can rearrange the target's existing groups of the same names once). An unconfirmed baseline (marker never consumed, verify superseded, the second group check not completed, offline launch, stash-pair install) is otherwise read **additively**
(new groups and memberships, plus that one-time order seed). When a seat's group is read for the first time, the sessions in it stay there, and reach the other seats, even if another seat had moved them to a group that was then deleted. A store that is not a clean read, a missing workspace entry, **every** group (or every membership) gone at once, a vanished session record or an unmappable key is **no evidence** and never deletes anything.
The verify moves the seat's log position (`cursor`) to the log head recorded at the stage only when the marker and base are consumed **and** the staged pair is installed; a stash-pair fallback moves neither the cursor nor `deferred`.

**Commit order.** The group state is written first, then the pin state; a failed group write skips the stage before the pin commit; a departure the group state acknowledged and the pin state lacks is re-read for pins only. With groups on a marker is
replaced or dismissed only when **both** state files acknowledge it. A group state that cannot be read skips only the group part.

**`group edits on <seat> not synced`** (`groups_redo` in `result.json`): some or all of the group edits made on that seat in its last visit were dropped; `report.txt` says why. Either the visit was never confirmed (then only
renames, deletes, un-groupings and a new group order are lost, and a session un-grouped there earlier and now back in the group its second copy stayed in: `is back in the group`, but see "A move the app did not keep" below), or its groups could not be read at all, or the visit, on a seat the group sync had already read, had no usable baseline (after a failed install, a refused config or recreated databases) and nothing in it could be compared: every group edit in it is lost, new groups and memberships too, and the line
appears even when no group was edited. It also appears when a group is missing or has another name, a session is in no group any more, or the group order differs from what the last switch delivered, and the visit was not confirmed (`report.txt`: `not as the last switch delivered them`): the app may not have kept it. If you changed nothing there, do nothing: redoing it could undo the real edit on every seat. Its pins were synced, unless the line says `edits on <seat>` (pins too), `report.txt` says it was the seat's first departure (no pins to compare), or the line says `skipped` (the stage may have stopped before saving anything).
To redo one, make it on a seat that does **not** have it yet: repeating it where you made it changes nothing, so nothing is synced (a rename can also be given a different new name there). Make a **new** switch into
that seat (if the app is on it now, or that switch reports a problem, switch to another seat and then to it again), leave the app open for five minutes, then make the edit: in the first minutes, and in the visit right after a failed install, it would be dropped again. Offline, when the app is slow to upload, or while another process holds the seat lock, the visit can still be unconfirmed after that; the next switch then names the seat again.

**Known limits (residuals).**
- **Sections.** The app takes every section position from the staged list whenever the upload touches sections. A reorder made elsewhere since the seat's stash was taken is therefore lost when an order op, a delete or a rename is delivered with it; a created group lands at the app's default spot when no order op places it (reported as disputed, not sent again).
- **Reordering around a group the last switch delivered.** When the last switch into a seat created or renamed a group there, a change of order between that group and any other group, made in that same visit, is not synced, and nothing reports it (unless other groups changed order among themselves too: then, in a confirmed visit, the whole order is synced). To sync it, make the same move on a seat that still shows the old order, in a visit where the sync did not just create or rename that group, after leaving the app open for five minutes.
- **A move the app did not keep.** When the app puts a session the last switch moved or un-grouped back into its old group, and the seat is left before the visit was confirmed, that looks like a move made there: it is synced to the other seats and not reported. Move the session again. (One case is reported as `is back in the group` and not synced: a session un-grouped on this same seat in an earlier visit, whose second copy stayed in that group. If a delete from another seat should have removed that group, it can be synced after all, and the group then comes back on every seat.)
- **A synced group can be there and not be shown.** The app hides a group with no visible session on that seat or device unless "Group and sort" > Show > "Empty groups" is ticked in the Code sidebar (off by default). The sync does not change that option.
- The only or last group of a workspace cannot be deleted through the sync (that looks the same as the store having lost its groups); delete it on each seat. The same holds for the only group (or the only membership) that the last switch into that seat did not itself change: groups the sync just delivered there do not count, so with two groups, one of them just renamed by the sync, deleting the other is not synced. And when the last switch changed every group (or every membership) itself, losing all of them at once is not synced either. `report.txt` says `gone at once`.
- The first confirmation read is at ~75 s after launch, not plan v8's 5 s polls for changed installed bytes with a 20 s cutoff. It repeats ~105 s later. A quick edit before confirmation can look like an edit made elsewhere. If it undoes this seat's own last departure edit, the check can instead say "redo it" and delay the edit by one visit.
- If the app rejects the base, or its merge throws, it uploads the full staged store unmerged (the verify cannot see that). A store key a future app build adds is missing from the base (local wins for it): `fixtures/dframe-wire-keys.json` pins the list; re-run the journey after an app update. The section list goes into the base as stored (the app's own normalisation of it could not be read); the journey proves its order live.
- Two groups of one name on a seat stay two groups; a rename onto a name another group holds makes two groups (reported). Hand-made duplicates made elsewhere are reported by the verify.
- **A delete the app kept, unseen.** When a delete is installed on a seat but the check after launch never observed it (superseded or did not run), or the seat was left before the app took the upload, and the app keeps the group there, the group stays on that seat; a rename made there in that visit is not synced, and each later switch into that seat reports it as not deleted again. Delete it on that seat by hand.
- If the app restores a kept group's members only after the check's first read, the group counts as edited on that seat and returns on every seat.
- **One unreadable seat.** A seat whose store holds a value the sync cannot write back (for example a broken character in a group name) has its groups left out of every switch to it until the value is fixed; pins still sync and the switch's last line is a warning.
- **Un-grouping a seat's last grouped sessions.** The switch that delivers it also cleans the app's groups mirror. If another seat's app then writes an older mirror back, later switches leave it alone, also one that brings the seat a new membership (a store with no memberships looks like a wiped one), so the app can put those sessions back in their groups; un-group them again.
- After a saved read is replayed for a store that can no longer be read, the report still says to make them again; doing so is harmless.

**Reset and recovery.** `sidebar-sync.py --forget <seat>` also drops that seat's group baseline, log position (`cursor`, `deferred`, `gdeps`), group-id map and last-observed groups (its next entry is a bootstrap that reads the seat's groups additively, as if for the first time: enter the seat once before `--forget`, or a group another seat deleted meanwhile comes back on every seat with its sessions). It refuses, and deletes nothing, when `.sidebar-groups-state.json` cannot be read: try once more, then use `--reset`;
`--reset` also deletes `.sidebar-groups-state.json` (last). The pin state file stays version 2 and is not touched by groups, so going back to the pin-only scripts is safe: they ignore the group state file and the extra baseline fields, and pin intent and departure lineage are unchanged.
Turning `sidebarGroups` off later leaves the group state file in place (it is simply not read); delete it only together with `--reset`.

**Release gate.** Leave `sidebarGroups` off until the owner-run `windows\journey-sidebar-groups.ps1` passes on the machine that will use it (the script needs the setting on while it runs) (seats C to D to C: create and the new group's position, case-only rename, move, reorder, delete, un-group, one edit made elsewhere that changes the server's groups and sections, one elsewhere delete, and an unchanged visit that must log zero ops), each expectation checked after the relaunch and after the ~3 minute poll. Before the first live stage read the dry run
(`py -3 -I windows\sidebar-sync.py --dry-run --groups --target <seat>`): its "picked up from elsewhere" lines are what each seat's first entry turns into ops. Re-run the journey after a Claude desktop app update.
Tests: `windows\test-sidebar-sync.py` (the group cases are named `G ...`; `--groups-only` runs just those), `windows\test-sidebar-groups-rotator.ps1`, `windows\test-sidebar-group-probe.py`.

## Desktop app session history (`claude-sync-history`)

The **CLI** (`claude --resume`) sees every session, because all accounts share one
`~/.claude/projects` transcript store. The **desktop app does not scan that store** — it
lists only sessions it has a small *pointer record* for, in its own private index under
`%APPDATA%\Claude\claude-code-sessions`. So sessions started under another account/seat never
appear in a seat's history on their own, and sessions run only in the terminal are never added (records
earlier versions of the sync fabricated for them stay until you delete them in the app).

`claude-sync-history` copies pointer records of the app's sessions worth keeping and **never removes a record**
(pruning was removed 2026-11-16). A session is copied to the seats that lack it only if some seat already has an
**app record** of it (not one this script fabricated on an earlier run), a real record names it as its parent or chain
root, or it is pinned (as a run with flags synced resolved it: with the app open, or the flag state file in use or
unreadable, such a session waits for the next synced run), and only if it is **recent**
(last activity within `-MaxAgeDays`, **default 7**; `0` = no age limit) AND matches a keep category.
A session pinned on any seat that belongs to the synced workspace (`-Cwd`), with its transcript on this
machine, is copied too, whatever its age, and so is every session linked to a kept or pinned one by `spawnedFrom`
that has its transcript on this machine and an app record on some seat (see *Side sessions and families* below). Pinning follows the records' `isStarred` flag, which the sync
spreads to every seat, not the sidebar's own pin list (see below).

**Old sessions are archived (2026-11-16).** A `-Cwd` session whose transcript is on this machine
and was last written more than `-MaxAgeDays` ago (UTC) is archived on every seat (not one whose only transcript is in an app worktree folder). It is then remembered in
`.flag-state.json` (`autoArchived`, session id → value), so this sync will not archive it again for age while the entry stays. The value is one of four kinds:

- a plain date: archived for age by this sync; if its transcript is written again after that date and is recent (a resume, or a CLI process exiting after a long idle, which appends a few lines) it is un-archived once, and archived again when it goes stale (if its records were all removed and recreated meanwhile, it simply stays un-archived);
- `kept <date>`: you un-archived it (a change the sync sees, at any age and in any run, also with `-MaxAgeDays 0` or another `-Cwd`, when the entry is absent or a date), or a record carries `autoArchiveExempt` (the app appears to set it when you un-archive a session it archived; inferred, issue #16); never archived for age again;
- `seen <date>`: it was already archived on some seat (by you or the app) when it became due; left alone, never revived;
- `revive <date>`: an un-archive the sync started and is finishing (a record write failed); the next run that is not held resolves it: un-archived, the entry is removed (archived for age again when stale); archived again, it becomes `seen`. (The sync does not record which records it wrote, so if you un-archive the failed record yourself before that run, the revive is finished as usual and the session is archived for age again when stale.)

If the state save fails, the sync errs toward leaving the session as it is (after an archive or revive it may then be recorded as `seen` or `kept`; both keep it as it is). A failed record write is finished on the next run (below).
The app itself may still re-archive a session on another seat, and the sync then spreads that (issue #16). Not
archived: a session pinned as the run resolves it, one written in the last 10 minutes, one with a record known from the last
run that can't be read, or one whose pin write failed that run. If an archive write fails on one record, the other records are
still archived and the failed one is archived next run. With a state file from before the record map (no `cli` map), any unreadable known record holds
every session and nothing is saved. `-MaxAgeDays 0` turns it off. It runs in the archive/pin step below, so only while the app is
closed; a run with the app open leaves it for the next one. With the app closed, `-DryRun` says how many sessions it would
archive. Limits: an un-archive the sync never saw as a change (made before this version first ran, or with the
state file deleted) is not known, so if the state file is deleted the next run archives every old session once
more (the exclusions above still apply), un-archived ones included. Rolling back to an older copy of the script prunes (moves out) the records of old
sessions again, kept ones included, and forgets `autoArchived`; redeploying this version does not bring them back:
restore them from `.pruned-history-backups`. Opening the app while the sync is writing can undo an auto-archive; the next
run then reads that as your un-archive and records the session as `kept`.
The sync runs at Idle CPU priority, or at Normal with `-Foreground`, which the rotator passes on a seat switch (it waits on the sync with the app closed; at Idle a busy machine stretched about 80 CPU-seconds to 20 minutes). It puts the caller's priority back when it ends, including when it stops on an error (the rotator runs it in-process after a switch). Each run appends one line to `~/.claude-app-seats/.sync-timing.log` (elapsed wall and CPU seconds when each stage started, so a stage took the next one's figure minus its own; record reads the slim reader handed to the whole parse, the process's peak memory; past 2000 lines it is cut back to the newest 1000).

1. **Substantive** (the only category kept by default) — not an automated dispatch (merge-pr /
   address-pr, review agents, ping tests, bare slash commands) and ≥ `-MinAssistant` assistant
   turns (default 6);
2. **Interrupted** — a NON-automated session whose transcript doesn't end with a completed
   assistant turn (died mid-tool-call, hit max-tokens, or was Esc-interrupted): resumable
   work, kept even if short (≥ 2 turns). Automated dispatches are excluded — their
   transcripts routinely end at a tool_result even when they finished normally;
3. **Died-pre-merge merge-pr / address-pr** — no merge-success marker AND an unclean tail
   (≥ 2 turns): the run crashed before merging, so it stays findable. Runs that finished
   without merging by design (PR parked for the owner) end cleanly and are not copied.

Categories 2–3 are **OFF by default** — pass `-KeepResumable` to enable them (they stay
CLI-resumable either way). When on, they only count files not modified in the last 10 minutes
(still-running sessions).

**Titles:** records get real titles — an existing well-titled record from another bucket is
cloned (preserving the app's own AI titles); otherwise `/rename` customTitle → your first
typed prompt (`~/.claude/history.jsonl`) → summary record → first instruction in the
transcript → datestamp as last resort. Old `Session <datestamp>` records are retitled in
place. It writes to **every account bucket** — accounts that never tracked the workspace get
seeded with the shared workspace guid (fixed 2026-07-06: they used to be silently skipped,
which is why a fresh seat showed an empty history). An app session recorded on one seat is
copied by the next sync into every other seat's bucket; a session run only in the terminal is
left out. Idempotent — re-running is safe.

**Stale records are reconciled (2026-10-05).** Each seat has its own record per session, and the
app resumes from the record's `lastAssistantUuid`. Records used to be created once and never
refreshed, so a seat last used days ago showed the session only up to that point (seat A's FABDEM
record stopped at 09-29 while the transcript ran to 10-05). Every sync now finds the record that
points at the transcript's last assistant turn and copies its session state (`lastAssistantUuid`,
`completedTurns`, `postTurnSummary*`, activity times) into every record pointing at an earlier
turn. Originals are copied to `~/.claude-app-seats\.reconcile-backups\<timestamp>\`. Records
whose uuid isn't in the transcript, sessions touched in the last 10 minutes, and records that changed on disk
since the sync read them are left alone. A record that can't be written or added, or an account folder
that can't be created, is skipped with a warning and retried next run; the rest of the sync carries on. A record
that can't be read is skipped too, but warned about only when the archive/pin step runs and the record was
known from the last run, or (outside `-Quiet`) counted in the notice when no record matches the workspace;
otherwise silently. Every record the sync writes or
creates goes through a temp file and an atomic replace, so a killed run can't leave one half-written.

**Archive and pin flags follow you across seats (2026-11-03).** Each seat keeps its own record
per session, with its own `isArchived` and `isStarred` (the record's pin flag). Every sync compares each
record's flags with what it saw last run (`~/.claude-app-seats\.flag-state.json`): a changed flag
(archive/un-archive, pin/unpin) is copied to every seat's record of that session, and "on" wins if two
seats changed opposite ways. A record the sync has not seen before (the app made it since, say on a newly
used seat) counts as a change only if it is on, since a record the app creates starts off. If a record
can't be written, changed on disk after the sync read it, or a record the sync knew from its last run can't be read, the sync warns (naming the file). The change still reaches that session's other records, but its saved state is held back, so
the next run tries again from it. (No step writes the sync's older copy over a record changed on disk; a reconcile or retitle skipped for that reason is just retried next run, without holding the session.) Until it succeeds, changing that session back to how it was (archiving or
un-archiving, pinning or unpinning) may not stick (the same holds after a run whose state save failed); an unreadable record (including an empty one) holds its
session back until it can be read again (a file only in use clears by itself; a corrupt one must be restored or
deleted). One exception: a state file from before this version has no record-to-session map, so until its first
good save any unreadable record it knew holds every session back and nothing is saved. The first run, and any session never seen before, use
"on for any seat → on for all"; records the sync itself creates carry the session's flags (or none, if they
are made while the app is open, the state file is unreadable, their session is held back, or the state file predates the record-to-session map and a record can't be read). The app also lists each folder's archived
records in `archived-sessions.idx`; the sync keeps that list in step with the records. **This step runs only while the
app is closed** (checked before reading and again before writing; opening the app while the sync is writing can still undo a change) (the live app holds its records in memory and rewrites them), so in practice at a
`claude-account --switch`/`--rotate`. A run while the app is open (the 30-minute task, when it is enabled, or a manual
`claude-sync-history`) skips it; it says so only without `-Quiet`. The scheduled launcher uses `-NoWait` and hides the output. Originals are backed up
under `~/.claude-app-seats\.flag-sync-backups\<timestamp>\` (the newest 10 timestamp-named backup folders are kept). If the state
file is unreadable the step is skipped with a warning and the file is left as it is, rather than treated
as a first run; delete it to start again (the next run counts a flag set on any seat as set on all, and,
with the app closed, archives every old session of this workspace once more (unpinned, with a local transcript, no `autoArchiveExempt` record), un-archived ones included, because deleting it
also forgets which sessions were archived for age).

Sidebar groups sync only with `sidebarGroups` on (*Sidebar groups follow you across seats*). The sidebar's own pinned list is: at a seat switch
(`claude-account --switch`), see *Sidebar pins follow you across seats* above. The `isStarred` flag on a record is a different thing
from the sidebar pin; this sync copies the flag only.

Only `isArchived` and `isStarred` are synced. Records can also carry `autoArchiveExempt`, which the app
appears to set when you un-archive a session it archived by itself; that field is not copied, so on
another seat the app may archive such a session again, and the next sync then spreads it.

The script itself lives at `%USERPROFILE%\.grok\bin\sync-app-history.ps1` (the scheduled task and
`claude-app-rotator.ps1` point there); `windows/sync-app-history.ps1` in this repo is its source: copy it
there to deploy a change. This version of the rotator expects the sync redeployed alongside it: after a seat switch whose session carry
already waited for the sync's lock it runs the deployed copy with `-NoWait`, and an older copy lacks that switch, so the rotator then
falls back to `-Quiet` (a silent run) and says so. `rotator-sync --pull` does not deploy it: it copies the file into the live rotator folder,
which nothing runs it from, so a clean `rotator-sync --check` does not mean the running copy is current.

Before deploying this version, save the absolute workspace path as a single unquoted UTF-8 line in
`%USERPROFILE%\.claude\history-sync-workspace.txt`. The account-switch hook and the scheduled task
read that file on each run. Use the spelling recorded by Claude Code, including a final backslash
when the workspace is a share root and Claude Code recorded it with one.

Run this PowerShell command and paste the path at the prompt.

```powershell
New-Item -ItemType Directory -Force -Path "$env:USERPROFILE\.claude" | Out-Null
Set-Content -LiteralPath "$env:USERPROFILE\.claude\history-sync-workspace.txt" -Encoding utf8 -Value (Read-Host 'Workspace path')
```

For a workspace the desktop app has never used, start and save one session in the app on any account
so the sync can reuse the app's workspace ID. Before replacing the installed script, run the checkout
copy from the repo root in PowerShell. The preview runs at Idle priority in its own process.

```powershell
pwsh -NoProfile -Command {
  (Get-Process -Id $PID).PriorityClass = 'Idle'
  & .\windows\sync-app-history.ps1 -DryRun
}
```

Confirm that the `WOULD: added … record(s) for …` summary names the intended workspace. If an app
session that meets the copy rules above is missing from a seat, the preview should plan a clone (or an
addition when no seat holds a usable record). A session run only in the terminal is never added: when it
otherwise qualifies (recent, a keep category) and some seat of a recognised workspace lacks it, the run counts it as left out. Zero is expected when every eligible session is already present or none qualify. If the
preview says `no transcripts`, check the path and that the workspace has CLI transcripts for this user.
If it says `no app record on any seat has workspace`, the app has not recorded this path (letter case
aside: new records take the spelling the app already uses on that seat, or the shared one where the
seat has none): save one session for the workspace in the
app, or correct the path to the app's spelling. If it says
`no readable app record`, some records could not be read (the app may be writing them): close the
app and run the preview again before changing the path.

Manual runs can pass an absolute `-Cwd` to override the file. If neither is supplied, the sync stops
before opening the app's session index.

**The app reads its index at launch** — after a sync, new records appear when the app is
restarted (or the workspace reopened), not in an already-open window.

```
claude-sync-history                      # sync the configured workspace (copy recent 7d + substantive; archive older)
claude-sync-history -DryRun              # preview what would be added/archived, change nothing (it still writes the classify cache, the record cache, the run lock file and a timing-log line; no session record or flag state changes)
claude-sync-history -MaxAgeDays 14       # widen/narrow the window (0 = copy all ages, no auto-archive); also the archive age:
                                         # a smaller value archives the sessions older than it on every seat; later runs with the default do not un-archive them (unless its transcript is written again: then it is revived)
claude-sync-history -KeepResumable       # also keep interrupted / died-pre-merge runs
claude-sync-history -MinAssistant 10     # stricter "substantive" bar
claude-sync-history -Cwd 'C:\path\to\project'  # a different workspace
```

- Script: `%USERPROFILE%\.grok\bin\sync-app-history.ps1`
- **Only app sessions.** A session is copied only when some seat already has an app record of it. A session that exists only as a
  CLI transcript (run in the terminal) is never added to the app, nor is one whose only records this script fabricated on
  earlier runs (the app rewrites a record once a turn is run there; a session pinned as a synced run resolved it, a record that differs from what the
  sync writes in a field it fixes (permission mode, effort, title source, turn count, the four lists and so on), has any
  other key (pin and archive flags aside), or lacks one -- and a session a real record names as its parent
  or chain root, count as the app's); the run reports how
  many it left out. Records earlier runs fabricated are not removed.
- Records it creates are tagged `permissionMode:"default"`; transcripts are never touched.
- **Side sessions and families.** A kept (or pinned) session brings every session connected to it through `spawnedFrom.sessionId`
  (its side sessions, what it was spawned from, their siblings and so on) whose transcript is on this machine and that some seat has an
  app record of (a session the app started a side session from counts as having one), whatever their length. Sessions whose transcript
  is only in an app worktree folder of `-Cwd` are classified and kept like any other, with or without a parent, but are not archived for age; they (transcripts only under `~/.claude/projects/` folders named after `<-Cwd>\.claude\worktrees\<name>`, `<enc>--claude-worktrees-*` except at a drive or share root) are carried too, only from a worktree-cwd record (so
  they keep their worktree folder, its repo part respelled the way the destination seat spells the workspace), and are never fabricated (no well-titled worktree record on any seat: skipped, and counted
  when some seat has an app record of them). A session whose transcript is in
  the repo folder is copied as before, from a record whose cwd is `-Cwd` (a blank-titled one as a last resort, rather than
  fabricating). Pass 1.5 catches up an existing worktree record only while the app is closed, when another seat has a
  record at the tip of the transcript for the exact same worktree path and that tip descends from the record's current
  turn. Unclear paths and divergent branches are left alone. This preserves the destination record's own cwd, session id,
  links and worktree metadata, and does not widen the age-based archive rule.
  Every copy gets a new session id, as before: the same id on two seats would share state the app keys by session id for
  the whole machine (`git-worktrees.json` leases a worktree to one, `side-session-notes\<id>`, `claude_desktop_config.json`).
  A carried child's `spawnedFrom` names the parent id, and its `startChain` the chain's first session id, that its own seat holds, when that seat holds it or gets it this run; otherwise they are copied as is, unless this run skipped that session's own copy (its source could not be read, or changed since the scan chose it): then the child waits for the next run too, as the skipped one does (when the skipped one comes first in the clone order, which follows `spawnedFrom` only: a chain root that comes later is not waited on, #59). A clone source with no link, or whose link names a parent id no seat holds, first takes the link another record of the session in this repo carries whose parent some seat holds; a source with no link takes any link when none resolves, and one whose own link is dead keeps it. `startChain` comes from the same record; when that record has none, the source's own `startChain` is kept only if the seat being written holds its first session (a grandparent, held or written this run). A record fabricated without a source also gets a different id on
  each seat. A family member deleted on one seat comes back on the next run while its family is kept and another seat has an
  app record of it, as a kept session always has.
- **Read-only audit of old copies (#33).** The sync does not re-key old records. To check for IDs left shared by an earlier build,
  run `py -3 -I -B windows\audit-session-ids.py --snapshot "D:\offline-index"` on a **private, offline copy** taken while the app
  and sync are stopped. Include `claude-code-sessions\<account>\<workspace>\local_<guid>.json` for every account under that folder.
  Optionally include the empty directory names under `side-session-notes` and a copy of `git-worktrees.json` at the snapshot root.
  No transcripts, note contents, login files or app config are needed. Do not upload the snapshot.
  The command prints counts, not IDs: cross-account filenames vs. actual shared IDs, how many of those IDs share a CLI ID,
  references to those IDs in parent/chain fields, and IDs with a notes directory or an exact worktree JSON key/value mention
  (not proof of a lease). A missing optional source is `null`, not zero. `records_without_cli_id` counts readable records with
  a valid session ID but an absent, null or blank CLI ID. Those records still count toward shared session IDs, not toward confirmed
  CLI agreement. Exit 0: no shared IDs found in the supplied index; 1: shared IDs found; 2: incomplete (unreadable, inconsistent
  or linked entries, or too few accounts). Even on exit 2, the report calls out confirmed shared IDs.
  If IDs are shared, preserve the backup and check references before any repair. This does not establish which seat owns an
  original, inspect all app-managed references, or change anything.
- **No record is moved or deleted.** Runs before 2026-11-16 moved pruned records to
  `~/.claude-app-seats\.pruned-history-backups\<timestamp>\`. Tune what's "substantive" via
  `-MinAssistant` and the `$AutoSignature` list at the top of the script; `-NoPrune` is still
  accepted and does nothing.
- Runs automatically after every `claude-account --switch`/`--rotate`, **and every 30 minutes
  when enabled** via the Windows scheduled task `Claude app-history sync` (hidden window, via
  `sync-app-history-hidden.vbs`; classification cached in
  `~/.claude-app-seats\.sync-classify-cache.json` so periodic runs only re-read changed
  transcripts, and without `-KeepResumable` only their start: up to the first instruction and `-MinAssistant` turns).
  Manage: `Disable-ScheduledTask` / `Enable-ScheduledTask -TaskName 'Claude app-history sync'`.
  Manual runs still fine any time.

**Hidden task results.** If you use this task, back up the existing launcher and copy
`windows/sync-app-history-task.ps1` and `windows/sync-app-history-hidden.vbs` next to the current
`%USERPROFILE%\.grok\bin\sync-app-history.ps1`. The task action must run this VBS file through
`wscript.exe`. Copying files does not enable the task or change its action. The launcher waits for
PowerShell 7.5+ and forwards its exit code to Task Scheduler's **Last Run Result**. A busy lock is a
normal skip (0). Check the workspace setting for a script error (1), missing or ambiguous transcript
folder (2), or no readable app record for the workspace (3). Run the preview above for details.
The scheduled launcher does not save command output.

## Troubleshooting — app sidebar empty on ONE seat (others fine)

Data is intact; the seat's claude.ai **web-view state** (Local Storage etc., the dirs the
app rotator swaps) got damaged/incompletely restored by a swap. Fix (2 min): from a PLAIN
terminal, `pwsh -File C:\Users\User\.grok\bin\reset-seat-webview.ps1` — quits the app,
MOVES that seat's web-view storage to a timestamped backup under `~/.claude-app-seats\`,
keeps login cookies, relaunches. Confirmed working 2026-07-20 (seat B). Do NOT chase the
`[watch-record] i.on is not a function` warning (fires on every seat, harmless) and do NOT
assume data loss.

## Desktop-app install flavour (MSIX vs Squirrel) — why path matching is doubled

The desktop app ships in two packaging formats, and **five scripts detect the app by
executable path**, so the format matters to them:

| | MSIX (packaged) | Squirrel (plain install) |
|---|---|---|
| Installs to | `C:\Program Files\WindowsApps\Claude_<ver>_x64__pzs8sxrjxfjjc\` | `%LOCALAPPDATA%\AnthropicClaude\app-<ver>\` |
| Process path | `...\WindowsApps\Claude_*\app\Claude.exe` | `...\AnthropicClaude\app-*\claude.exe` |
| Updates via | Windows deployment stack | its own `Update.exe` |
| Ships `cowork-svc.exe` + VM disk | **yes** (Workspace/Cowork works) | **no** |

**2026-08-09:** the MSIX was removed. Windows had flagged it `Modified, NeedsRemediation`
and refused to activate it, and because it was Developer-signed and sideloaded (not in the
Store, not in winget) there was no source for Windows to remediate from — so it could never
launch again. That is what made "the app won't open until I completely reinstall" recur for
weeks. The machine now runs the Squirrel build only; **Workspace/Cowork is unavailable**
until an `.msix` is obtained direct from Anthropic.

Consequently all five match **both** app paths, so they keep working with either install
(MSIX or Squirrel); the fifth also lists the CLI's paths and counts every other `claude` process as the app:

- `rotator-functions.ps1` → `claude-kill` — *spares* the app; without the `AnthropicClaude`
  exclusion it would kill the desktop app it exists to protect.
- `claude-app-rotator.ps1` → `Get-AppProcs` — backs `Assert-Closed`. If this fails to see a
  running app, a `--switch`/`--capture` swaps `Local Storage`/`Network`/`IndexedDB` under a
  live app, which is the known cause of the empty-sidebar corruption below.
- `reset-seat-webview.ps1` — quits and relaunches the app. Also fixed 2026-08-09 to match by
  path rather than process *name*: the name `claude.exe` is shared with the Claude Code CLI,
  so the old check force-killed in-flight CLI sessions too.
- `claude-resume-sessions.ps1` — *excludes* the app from the interactive sessions it resumes.
  The app's main process carries no `--type=` switch, so with only the `WindowsApps` test it
  passed every other filter and would have been killed and "resumed" as if it were a CLI TUI.
- `sync-app-history.ps1` → `Test-AppUp` — the opposite way round: every `claude` process counts as the app
  (and so does any `.exe` run from the app's own folder, `AnthropicClaude\app-*` or `WindowsApps\Claude_*\app`,
  whatever its name; helpers under `resources\` are not counted) unless it is at a known Claude Code CLI location (`~\.local\bin`, `%APPDATA%\Claude\claude-code\*`), so an
  unfamiliar install path skips the archive/pin sync instead of writing under a running app. Update the CLI
  locations there if the CLI moves.

## Notes

- **Tokens are secrets.** Never commit `~/.claude-cli-accounts`. They are stored locally
  only and never printed — the tool shows SHA-256 fingerprints, not raw tokens.
- **One active account at a time.** A switch is global: plain `claude` and app-spawned
  sessions follow the last switch. Already-open terminals keep the account they launched
  with (their env token is fixed at launch).
- **Sessions are shared, app history is not.** All accounts write transcripts to
  `~/.claude/projects` — and that includes **app-started Code sessions**, so `claude --resume`
  lists them directly with no sync needed (verified against the v2.1.197 picker internals: it
  scans the project dir and hides only SDK/daemon/sidechain sessions and ones with no extractable
  title; `claude-desktop` sessions all pass). Exceptions that can never reach the CLI: remote/
  cloud sessions and cowork agent-mode sessions (no local transcript), and plain chat (non-Code)
  conversations. The desktop app's history GUI is the opposite: it only lists sessions it has a
  pointer record for (its private index under `%APPDATA%\Claude\claude-code-sessions`), so a session
  run only in the terminal is not added there: `claude-sync-history` (automatic on every
  `claude-account` switch, or run it manually) only copies the app's own records to the seats that lack them. Records
  that earlier versions of the sync fabricated for terminal sessions stay until you delete them in the app.
- **Desktop-app login is separate.** `claude-account` (`claude-app-rotator.ps1`) swaps the
  Electron app's own login under `%APPDATA%\Claude`; this CLI rotator does not touch it.

## Auto-resume after a rotation (`claude-resume`)

After you rotate seats because a session ran out of usage, these nudge every running
session to continue on the new account. All the input plumbing lives in
`SessionInput.ps1` (focus + Unicode `SendInput`) and `Inject-ConsoleInput.ps1`
(`WriteConsoleInput` for classic conhost windows).

- **`claude-resume`** (`claude-resume-sessions.ps1`):
  - **VS Code sessions** are pinned to the seat token they launched with, so they are
    **exited and relaunched**: each session's id + cwd are read from its process, it is
    killed, then a fresh VS Code terminal is opened (`Ctrl+Shift+``), `claude --resume <id>`
    is run (the `claude` profile function injects the now-active seat token), and the word
    **`resume`** is typed in. ConPTY terminals can't take `WriteConsoleInput`, so this path
    uses real keystrokes and briefly steals focus — **run it while away.**
  - **Own-window CLI sessions** (e.g. merge-pr's conhost windows) are already on a spendable
    account, so they just get **`resume`** typed in via `WriteConsoleInput` (no focus steal).
  - The session running the script (and any app-spawned `stream-json` session) is skipped.
  - `-DryRun` previews; `-VSCodeOnly` / `-OwnWindowOnly` scope it; `-Prompt <text>` overrides.

> **Why `WriteConsoleInput` for conhost but keystrokes for ConPTY:** a headless pseudoconsole
> test confirmed `WriteConsoleInput` records are not delivered to a ConPTY client (VS Code /
> Windows Terminal). Classic conhost windows (what `cmd /c start` makes under the current
> "Let Windows decide" default) do accept it. If you switch the default terminal to Windows
> Terminal, own-window sessions become ConPTY and need the keystroke path instead.

## /seats (status inside a session, no model turn)

A Claude Code mod at `mods/seats/ (installed via --plugin-dir or a plugin folder)`
adds `/seats` (runs `claude-cli-account.ps1 --status`). A `command.run` hook answers the command itself, so it costs
no model turn; the status run itself is the usual live read (~5s, tiny probes). Built 2026-11-01,
tested headless with `claude -p --plugin-dir <mod folder> "/seats"`. Needs Claude Code 2.1.287+.

## Agent Dashboard (`usage-history.py`)

The Agent Dashboard is a local app. `usage-app-install.ps1` registers the logon task `Claude usage dashboard`,
which runs `usage-history.py --serve` on `127.0.0.1:8787` at Below Normal CPU priority (the task starts at Task Scheduler priority 6, Normal class, rather than the default 7, which is Below Normal and reportedly lowers disk and memory priority too, and `--serve` lowers its CPU class to Below Normal), above the Idle test and build runs agents start (with `--state-dir` naming the folder when
`QUOTA_STATE_DIR` is set at install, since a scheduled task does not inherit the installing shell's environment), and adds the Start-menu shortcut
`Agent Dashboard` that opens the page as an app window (install and `-Uninstall` also remove the shortcuts of the
app's earlier names, `Quota Management` and `Quota`). The task keeps the settings it was registered with, so after a pull that changes `usage-app-install.ps1`
re-run it from the rotator folder (a re-run keeps the task's `--port` and `--state-dir`: `-Port` and `QUOTA_STATE_DIR` are only needed to change them, and the installer says which values it reused). `rotator-sync` says so on later pulls;
the pull that brings the move to priority 6 runs the old `rotator-sync`, so re-run the installer once by hand after it. Until a re-run, the server still lifts its CPU class
and its main thread, but disk and memory priority stay as the task was registered. Every 5 minutes the dashboard reads each
seat's `usage-cache[-fable].json` (it never probes), appends a line to
`.usage-history.jsonl` (35 days kept) in its state folder (`~/.claude-cli-accounts`, or `QUOTA_STATE_DIR` / `--state-dir`), and rewrites
`usage-dashboard.html` there from `usage-dashboard.template.html`. The page shows
the weekly quota left (all models or Fable) as a share of the whole pool (100 % = every seat full; the headline says how many seats), the usage rate in % of the whole pool per hour, and a projection of
when the pool runs out, with each seat refilled at its weekly reset. The app asks the server for fresh data every minute without any spinner or message (it redraws only when something changed), and a page opened from `usage-dashboard.html` reads that file again every 5 min.
**Refresh** (app only) reads every provider AT ONCE, one thread and one lock each, so the wait is the slowest provider, not the sum: it probes every Claude seat (`claude-cli-account.ps1 --status`), asks Grok, Gemini, Kimi and Muse, and then samples again
(on the PC this was built on, a full Refresh went from 8.8-23 s, median 12 s, to 3.5-6.9 s, median 3.7 s). Each provider tab also has a small refresh icon of its own that refreshes only that provider and spins while it runs; the other tabs stay usable.
`POST /api/refresh` with the body `{"provider": "<id>"}` (`claude`, `codex`, `grok`, `gemini`, `muse`, `kimi`) does the same: 400 for an unknown or non-string id, 409 when that provider is already refreshing; the refresh reads only that provider's live source (the others keep their cached readings); with no body it refreshes all of them, skipping any that is busy (`Store.refresh`, `Store.plock`, `run_live`, selftest). A switch or reset still refuses (409) while any provider refreshes, and a refresh refuses while one runs.
It updates Codex too when
`codexUsageScript` (and `codexUsageArgs`) in `rotator.local.json` name your Codex usage command (a `.ps1` runs under pwsh, a `.py`
under `py -3`; see `rotator.local.example.json`): Refresh runs it at Below Normal and never kills it; still running after 120 s, the page
says Codex is still updating and the Codex lock is held until it ends (the other providers' are not), then the dashboard samples again (`codex_usage_argv`,
`run_codex_usage`, `Store.codex_usage_wait`, selftest). Unset, the Codex tab says Refresh cannot update it and how to set it up.
`--render` re-renders without sampling; `--selftest` runs the checks. `--backfill [--days N]` rebuilds past history (Claude from
`.rotate-log.txt`, Codex from the session logs) and is safe while the app runs: every write to the history file holds
`.usage-history.jsonl.lock` (`hist_lock`), and a writer re-reads the file when another process changed it (selftest block A).
The provider cache has its own `.usage-providers.json.lock` (`pcache_lock`). Both are OS locks on the open lock file
(`file_lock`: `msvcrt.locking` / `fcntl.flock`), released when the holder exits, so a crash never leaves one held.
A provider cache that exists but cannot be parsed is never replaced by an empty one: a read-modify-write (`pcache_txn`, `pcache_merge`) raises `PcacheError` and leaves the file alone
(one copy is kept as `.usage-providers.json.bad-<mtime>`; a plain read just sees it as empty, and so does a 0-byte file), the sampler logs it and keeps sampling, the reset and clear actions answer 500 with the same message, and every save is flushed to disk before it replaces the file.
The page then shows that message in a banner above the page (an alert, read out when it appears or its text changes and not again on each refresh; a read that fails with an OS error is retried twice, 0.2 s apart, before the banner appears), with every Apply / Resend / Clear button hidden. To recover, check the seats' limits first, then repair or delete the file; deleting it forgets pending resets.

The projection uses, by default, a **typical-day profile** (button `Typical` under `Rate over`): the expected %/h for
each local hour of the day, built from the limit's whole history (up to 35 days), so nights and weekends are not
extrapolated at the daytime rate. `1h`/`3h`/`6h`/`24h` hold that recent rate flat instead. `--backtest` replays the
history, projecting 24 h ahead from every 6 h point with each method (the profile built only from data before that
point), and prints each method's mean absolute error; run it again once more history has accumulated.
Account tables badge the seat each tool is on with a blue `CLI` or violet `App` pill (Codex's app and CLI share one login, so `App`; the provider header repeats them with the seat letter) and colour
each cell: for Claude from the API's own status for that window (`allowed`, `allowed_warning`, `rejected`), for Codex,
xAI, Gemini and Muse green below 85 %, yellow from 85 %, red and `capped` at 100 %. A Codex seat with a banked reset gets an
`Apply reset` button (app only; it asks first) that runs `codexRedeemScript` (`rotator.local.json`; there is no default)
with `--account X --confirm`; unset, or with no such file, the button is not shown. The script is never killed (it copies refreshed credentials back as it ends): one still running after 90 s
gets the answer "still applying", and every other action waits (409) until it exits (`Store.codex_reset`, selftest).
The script mints a new claim on every run, so before it runs the seat is marked unconfirmed (`codex_pending` in the
provider cache). A clear answer from the script (`redeemed`, `no_credit`) drops the mark, except a `redeemed` one (or one
the script reports already redeemed) whose follow-up read failed: there is no new reading to show, so the mark becomes an "await" mark, the seat shows "Reset applied;
waiting for a new reading" with no Apply button, and the first reading of that seat taken after the reset, from its usage cache or its session logs, lifts it. If the provider cache cannot be written once the reset is confirmed, the page is still told it applied (the failure is logged) and the earlier unconfirmed mark stays, so the seat keeps "Last reset unconfirmed" until `Clear`. Anything
else (a crash, unreadable output, the script's own error) keeps the mark, and the seat shows "Last reset unconfirmed" with no
Apply button (the server refuses it too). No reading lifts an unconfirmed mark, not even a lower banked count: a count can drop
for another reason (a credit expiring, one used elsewhere) or before the claim lands. It stays until the user's `Clear`, which asks first
(Cancel is the default) and then drops it (`POST /api/codex-reset-clear`, `Store.codex_reset_clear`); that is for after
codex-usage shows the reset was not used. The reset column stays on show while any seat has a reset action or a pending
state, even with nothing banked (selftest, `usage-sim.test.js`). **Gemini** is read from Google's Cloud Code quota API with the login the Antigravity app keeps in the Windows Credential Manager (`gemini:antigravity`), so the app need not be running and its newer versions (which no longer expose a local port) work. One window per quota group and bucket: "Gemini Models", "Claude and GPT models" and "Gemini 4 Argon", each with a Weekly and a 5-hour bar where Google reports both (`parse_gemini_quota`, `read_gemini_api`, selftest); a bucket Google reports without a remaining fraction counts as 0 left. Google's answer depends on the user agent the request carries, so it names the installed app's version (`antigravity/hub/<version> windows/amd64`) and uses the `daily-cloudcode-pa` host. The login's access token lasts an hour: an expired one is refreshed in memory only (the saved credential is never written back), with the OAuth client id and secret read at run time out of the installed `language_server.exe` (nothing secret is in this repo; the scan of that 200 MB file takes a few seconds; it runs once, and again only when that file has changed, as it does when the app updates, whether the last scan found them or not). No saved login: "Sign in to Antigravity once"; a refused refresh: "Antigravity sign-in expired — open Antigravity". Only a PC with no saved login at all still tries the running app's language server (`read_gemini`, `parse_gemini`: its groups are "Pool 1", "Pool 2"... and a group of one model carries that model's name). The Gemini address shown with "Show emails" is the one in the saved login (`id_token_email`), not the Gemini CLI's `~/.gemini` login; a read that has none shows it as unknown rather than a stale one, and a failed read leaves the last one.
**Kimi** is read from Kimi Code's own saved login (`<KIMI_CODE_HOME or ~/.kimi-code>/credentials/kimi-code.json`, by that name: no other file in the folder is ever used) with `GET <base>/usages` (`api.kimi.com`, or `api.kimi.ai` when the `region` file says `global`; `KIMI_CODE_BASE_URL` overrides): 5-hour, Weekly, and the two monthly caps when the plan has them (`kimi_seat`, `fetch_kimi`; tested against fixtures only). An expired login is not refreshed here (Kimi replaces the refresh token on every refresh, and writing Kimi's credential is not the dashboard's job): Kimi Code refreshes it the next time it runs, and until then the tab says to open Kimi.

**Account addresses ("Show emails").** Each comes from the login that is there now: Claude, the seat folder's `email.txt`; Codex, the `email` claim of the `id_token` in each home's `auth.json` (that one claim is read; a usage cache never supplies the address, and one that names another address is not shown for that home; after a sign-in to another account, saved readings and session-log points from before the dashboard first saw the change are not shown for it either; a usage cache that names no address is left out when it is from before that too); xAI, `email` in `~/.grok/auth.json`; Gemini, as above; Muse, `providers.meta.user_email` in `~/.config/muse/auth.json` (`XDG_CONFIG_HOME` honoured); Kimi, the `email` of its `GET {base}/me` (its login file holds none; a phone-only account has none, and an expired login is not asked; a read that cannot ask keeps the last address while `kimi-code.json` is unchanged, and one that is told there is none drops it). When a Muse, xAI or Kimi address changes to another one, readings from before that are not shown beside it. All reads are read-only. Addresses stay in the provider cache, the Codex homes' own usage caches and the page: never the usage history, the logs or the notes.

A reading over 1 h old is shown in a muted warning colour in the `Read` column, over 3 h in a stronger one. A Fable value read earlier than the seat's session and weekly readings shows its own "Read X ago" line in its cell, with the same two thresholds. A provider with nothing readable shows just its note (one signed out is hidden instead, see the Kimi row of the provider table).
Limit: a seat used elsewhere (the app, the VM) only updates when something probes it, so its line moves in steps.

Seats are not all the same size (a Codex Pro seat holds several times a Plus seat's allowance), so each seat has a **weight**: how many regular seats it
counts as. Set it in `rotator.local.json` (see `rotator.local.example.json`), per provider and seat label (a letter for claude and codex; grok's seat is `grok`, gemini's is `antigravity`, muse's is `muse`), first match wins: `seatWeights`
(`{"claude": {"A": 1}, "codex": {"B": 5}}`), then `planWeights` by the plan the provider reports for the seat (`{"codex": {"plus": 1, "pro": 5}}`; the plan name is
matched without regard to case), then 1. There is no built-in plan table: the providers do not publish exact multipliers, so you state them. Only Codex
reports a plan, as `plan_type` in its rollout logs (`~/.codex/**/sessions/**/rollout-*.jsonl`, read locally, nothing is sent anywhere; the plan never comes from `auth.json`);
for the other providers set `seatWeights`. A seat with a weight other than 1 shows a small `×5` badge next to its letter in the account tables. Out of the box every seat weighs 1 (the example file ships both maps empty); when seats of one provider report different plans and
none of them has a weight, the provider's panel says so and points here.
The pool stays a percent: the pooled % left is Σ weight × (1 − used) ÷ Σ weight, so with seats A (1) and B (5) at 50 % and 10 % used the pool is 83 % left, not 70 %.
Every pooled number is weighted the same way: the headline, chips, history line, usage rate, typical-day profile, projection (a seat empties when its weighted
capacity is used) and `--backtest`. A seat of weight 0 is left out of all of them. The per-seat percents in the table stay per seat, and "left across N seats"
counts seats, not weights. The **current** weights are applied to the whole recorded history, so changing a weight redraws the past too.

**Measured check (Codex only).** The weight is your statement, so the Codex table also shows a measured one, as a sanity check: from the rollout logs, the
tokens a seat spends per 1 % of its weekly allowance (input minus cached input plus output, the same for every seat), the median over the last 21 days, divided by
the same figure for the smallest seat of weight 1 (the unit the weights count in). It reads `Measured ≈ ×4.6 (12 samples)` under the seat, needs at least 5 samples
(`Measured: not enough data` otherwise), and turns amber when it is more than 30 % away from the configured weight (a ratio of the two, either way). It never feeds
the pooled numbers. A sample is the tokens between two whole-percent ticks of the seat's weekly meter, counted over ALL of that seat's logs merged into one timeline,
so several sessions running at once on one seat are added together (each log alone would see only its share of what moved the meter). Only samples from the seat's
current plan count. A seat with fewer than 5 samples in the last 21 days is measured on all its current-plan samples instead, and the line says how many and from when
(`Measured ≈ ×2.9 (8 samples, Nov 1–3)`). A log of the active login is credited to the seat whose known weekly reset matches. Claude, xAI and Gemini show nothing:
the rotator never sees their tokens.

**Suggested weight (Codex only).** When the measurement is both steady and far from the weight, the table adds `Suggested weight ×3 (24 samples)` under the
measured line and a `Copy setting` button that puts `"seatWeights": {"codex": {"B": 3}}` on the clipboard, for you to paste into `rotator.local.json`. Nothing
applies it, and a seat without a suggestion keeps today's lines. The rule (`weight_suggestions` in `usage-history.py`, selftest block I): at least 20 samples in
the last 21 days; the older and the newer half of them (by time), each measured against the same weight-1 seats, within 25 % of each other; the measured ratio
more than 30 % away from the current weight; then rounded (`nice_weight`) to the nearest 0.5 below 3, to a whole number from 3 up, and no suggestion if that
is the weight the seat already has. The suggestion's line and the copied fragment are `quotaSuggest` and `quotaFragment` in `usage-sim.js` (`usage-sim.test.js`).

**Banked resets (Claude).** The Claude table's `Banked resets` column shows the reset credits each seat holds: a count, then one muted line per credit
(`Fable reset · expires <date> (in N d)`), and the header chip adds them up. They come from Claude Code's own usage call
(`GET https://api.anthropic.com/api/oauth/usage?cedar_ember=1&skip_spend=1`), which is **undocumented** and **rate-limited**, so the
dashboard's sampler (`Store.credits_tick` and `Store.credits_read` in `usage-history.py`, parsed by `parse_cedar`, selftest block J) reads one seat per
5-minute tick and each seat at most once every **6 hours** (a seat whose app login is waiting for its organization, below, is asked again sooner: see there); a 429 or a sign-in error holds that seat for 6 hours, any other failure keeps the last good reading.
A setup-token (`token.txt`) cannot read credits: the call answers 403 "scope requirement user:profile", the cell says "Reset credits need a full Claude
login (not a setup-token)" and that seat is asked again only after **7 days**, unless the seat's credentials change first (any of the files that decide which login is used is written: the app seat's `config.json`, `owner-uuid.txt`, `meta.txt` or `email.txt`, or the CLI seat's `token.txt` or `email.txt`; a capture, a switch away from the seat and the keepalive's token refresh all write `config.json`. The hold then lapses and the seat is read at once, and a seat still refused is held again). So when the Claude desktop app has saved a full login for the **same
account** (`~/.claude-app-seats/<seat>/config.json`, kept by `claude-account`), the credit read and the Apply use it. "The same account" is
checked three ways: the app seat's `email.txt` or `meta.txt` names the seat's `email.txt` address; the snapshot is pinned to the app seat's
`owner-uuid.txt` (a snapshot of another account is refused, as `claude-app-seat-keepalive.ps1` does) and only that account's token entries are
read; and the token's organization is the one the seat's own probe recorded (until it is recorded the seat shows "waiting for this seat's first usage probe": nothing is sent, the setup-token is not tried instead, and no hold is set, but the seat is asked again after 15 minutes instead of 6 hours, so the first read after a probe records the organization uses the login (after 4 pending reads in a row, a seat that is evidently not being probed goes back to the 6-hour interval, unless its organization gets recorded meanwhile: the sampler reads a "waiting" seat at its next tick as soon as the organization is there; any other result clears that count, and a "waiting" note does not outlive a read that failed). While the organization is unknown the app login is not even decrypted: `app_login` looks at `usage-cache.json` and `owner-uuid.txt` before it starts `app-login-token.ps1`, and with no `owner-uuid.txt` the login is not used at all; **Refresh** runs that probe but does not read credits itself, the dashboard's sampler does at the next 5-minute tick once the 15 minutes are up, or at once when the organization is already recorded). Then that login's `user:profile` token is used: the helper is given the seat's organization (`-Org`) and looks only at that organization's entries, so a later-expiring login of another organization of the same account neither hides nor replaces it. An account whose login has no entry for the seat's organization shows "app login is for another organization; open the app on this seat to refresh": nothing is sent, the setup-token is not tried instead (it would only earn the 7-day hold), and the seat is asked again at the ordinary 6-hour interval, not the short pending retry. When the login is the seat's (owner and organization known) but the helper cannot tell (it times out, cannot run, or cannot read the login files just now), the read simply fails: nothing is held, the setup-token is not tried instead, no note is set, and the seat is asked again at the ordinary interval. A login file that stays unreadable is therefore silent too: the seat keeps its last reading, and **Apply** says to try again. `app-login-token.ps1` decrypts it **read-only** (it never refreshes a token
and never writes a file; the live seat is read from the app's own `%APPDATA%\Claude\config.json` when that holds a login, else from the seat's snapshot); an expired one shows "app login expired; open the
app on this seat to refresh", and a saved one the helper read but could not decrypt shows "the app login on this seat could not be read; open the app on this seat to sign in again" (no hold; a later transient failure, such as a timeout, leaves that note, and a successful read clears it) (`app_login`, `seat_token`, selftest; `app-login-token.ps1 -SelfTest`). This read changes nothing. The token is sent only in
that request's header and is never logged or stored. A seat that was read and holds no credits shows an empty cell, one never read `–`, and a seat with a
note (sign-in needed, rate limited, the two above) shows it, and the column stays for that note even when no seat holds a credit; hover the cell for the read's age. `"claudeResetCredits": false` in `rotator.local.json` switches all of it off, the Apply
buttons below included.

**Apply reset (Claude).** In the app, a seat whose last reading has a credit usable now gets one button per kind: `Apply Fable reset`, `Apply full reset`, and
`Apply weekly reset` / `Apply 5-hour reset` when such credits exist. Each asks first, in a dialog naming the seat, its usage, what that kind refills, which
credit it uses and when that expires, and warns when the window it refills renews on its own within 24 h. Confirming sends `POST /api/claude-reset`
`{seat, kind}` to the dashboard (same Host and `X-Quota-App` guards as Refresh, one request at a time across Refresh and both resets). The dashboard picks
the credit itself from the last reading, soonest expiry first, and never takes a credit id from the page; then it makes Claude Code's claim,
`POST https://api.anthropic.com/api/organizations/<org>/reset_rate_limits` with `{"program": "cedar_ember", "grant_id": ..., "request_id": ...}` (the
organization from the seat's `usage-cache.json`), and, on a confirmed reset, takes the spent credit off that seat's cached grants straight away (so the page never offers it again while the follow-up read is held by a 429, sign-in or scope hold, which would otherwise mint a second claim for it), then reads that seat's credits again, and then reads every seat's usage again (the live read Refresh runs, `Store.reread_usage`), so the reset window is no longer shown capped. A credit taken to 0 is dropped, and when it was the reading's `nextId` (the credit the "usable now" gate requires) that moves to the usable credit that expires soonest, or is dropped when none is left, so the seat's other kinds stay usable. The one exception is an `alreadyRedeemed` answer, which means an earlier send of the same claim landed: the claim records `sentAt`, the time of every send (the first and each resend, stamped right before the POST, once the seat's token and the CLI version are already resolved), and a reading taken well after the send before the one just answered (more than `SEND_SETTLE` s, a heuristic: twice the POST's timeout plus a margin) is trusted and left alone; any other reading is decremented, because a spent credit left on offer is worse than one taken off too many, and the server's next read is the final check. A seat whose token cannot be resolved sends nothing and stamps nothing. A claim saved without `sentAt` uses its creation time `at` instead. A claim with no confirmed answer (no reply, a 5xx, `unavailable`)
keeps its `request_id` in the provider cache, however old, until a resend settles it (so does a confirmed reset whose cache write then fails: the page is told it applied, the failure is logged, and the next Apply resends the same request id and gets "already applied"), so applying again retries the same claim instead of spending a second reset. While it is pending, that seat and kind keep a `Resend pending <kind>` button even when the reading no longer lists a credit of that kind (the blob's `resets[].pending`, from `pending_claims`), and the click resends the stored grant id and request id, never a new grant. A 429, 401/403 or missing sign-in on such a resend keeps the claim. A claim whose resend never gets an answer Claude recognises would stay pending for good, so next to `Resend pending` the seat shows `Clear`: it asks first (Cancel is the default) and then drops that seat-and-kind claim (`POST /api/claude-reset-clear` `{seat, kind, requestId}`, same Host and `X-Quota-App` guards, one request at a time, `Store.claude_reset_clear`). The page sends the request id of the claim it showed, and the server drops the claim only when that is still the pending one: settled or replaced meanwhile, it answers "That pending reset changed; reload to see it." and touches nothing. Use it only once the seat's limit shows the reset was not used: the next Apply then starts a new claim with a new request id. Code: `Store.claude_reset`,
`consume_reset` and `usable_grants` in `usage-history.py` (selftest block K); the kinds' wording is `QUOTA_RESET_KINDS` in `usage-sim.js`.

**Switching seats from the dashboard.** In the app, each seat row has a Switch column and each provider header a button; they run the rotators next to
`usage-history.py`, never a copy of their logic, so every rotator check (integrity gate, seat lock, VM-shared block, re-capture of the seat being left)
still applies. `POST /api/switch` `{provider, role, seat}` (same Host and `X-Quota-App` guards, one action at a time across Refresh, the resets and the
switches) runs, with no window. It waits up to 510 s for a Claude app `--relaunch` (which can wait about 60 + 150 s for the app to quit, plus up to 5 s per window it asks) and up to 120 s for any other rotator call; one still running then is never killed (a kill mid-switch can leave a login moved
aside but not replaced): the POST answers 202 "Still switching; the dashboard will update when it finishes." (with `since`, the switch's start time, which identifies that
switch), and the page then polls `GET /api/switch` (`{running, what, since, result}`) every 3 s, and once on load, showing "Still switching (…)" until it ends, then
its outcome (an older server with no `GET /api/switch` (404), or a 202 without `since`, ends the wait at once with "Still switching; the dashboard will update when it finishes."); a poll or result carrying another `since` is another switch's and is reported as such. Refresh, the resets and the switches stay refused (409) until the switch exits, when its outcome is logged and the
data rebuilt. A Claude app switch can take up to 3 more minutes than before when its session carry waits for a running history sync.

| Button | Runs | Asks first |
|---|---|---|
| Claude `Use for CLI` | `pwsh -NoProfile -File claude-cli-account.ps1 --switch <L> --no-usage` | no |
| Claude `Use for app` | `claude-app-rotator.ps1 --switch <L> --relaunch` | yes: "Quitting the Claude app ends the sessions running in it." |
| Claude header `Best seat` | `claude-cli-account.ps1 --switch best --no-usage` (`--best` only prints the ranking) | no |
| Codex `Use for CLI + app` | `codex-app-rotator.ps1 --switch <L>` | yes |
| Codex header `Next seat` | `codex-app-rotator.ps1 --rotate` (the next saved seat in order, not a headroom pick) | yes |

A button is left off the seat that already holds that role (its CLI/App badge) and off seats the rotator cannot use (Claude CLI: no `token.txt`; Claude
app: no captured `config.json`; Codex: no saved `auth.json`). The Codex buttons appear only when `codex-app-rotator.ps1` sits next to
`usage-history.py` (it comes with this repo, with `codex-cli-account.ps1` and `CodexDesktopProcs.ps1`, the one detector of the Codex app's processes, which the three Codex scripts dot-source and which loads `AppEndSession.ps1`). A Codex switch closes the app with the log-off messages (`Close-CodexDesktopApp`), because a plain window close only hides it in the tray. Those messages end the app at once, without its own quit, so they are sent only while its saved login has at least 10 minutes left and was not written in the last 30 s: ended while it renews the login, the app would lose it. If that check fails, the app refuses, or it is still running 60 s later, the script exits 3 with "Nothing was changed. Quit it from its icon in the system tray, then retry." (`codex-app-rotator.ps1 --force`, never passed by the dashboard, stops what is left by PID). The result shows as a toast: the exit code and the rotator's last unindented line, with tokens and email
addresses removed; the action is also written to the app log, and the data is reloaded so the badges move. Code: `switch_targets`, `switch_check`,
`switch_argv`, `run_switch`, `switch_outcome`, `Store.switch` in `usage-history.py` (selftest block L); the buttons are `quotaSwitchBtns` /
`quotaBestBtn` in `usage-sim.js`.

## Settings panel (`dashboard_settings.py`, `settings.js`)

The gear button in the page's top row opens the Settings drawer, so the rotator needs no terminal. The page loads `settings.js` (served by
`dashboard_settings.serve`); `usage-history.py` only hands `/settings.js` and `/api/settings/*` to that module. Every action needs the same
`X-Quota-App: 1` header as the other POSTs, and so does every GET under `/api/settings/` (only `GET /settings.js` does not); an action takes an existing seat's name (1 to 32 letters, digits, `-` or `_`, not starting with `-` or `_`) or a new name of letters only, and runs an
existing rotator as an argv list (no shell, no page text in a command). A long action is a background job: the page polls
`GET /api/settings/job?id=` and shows the last output lines (tokens and addresses removed) when it fails; one settings action runs at a time and
it also waits for a running Refresh or switch. A rotator started this way is never killed. Tests: `test-dashboard-settings.py` (fake command runner,
temp folders).

| What | How (`POST /api/settings/action`, `action` =) |
|---|---|
| Claude CLI: add a seat | `claude.cli.add` opens `claude setup-token` in a visible console; `claude.cli.import` takes the pasted token, writes it to a private temp file and runs `claude-cli-account.ps1 --import <L> <file> [--replace]`; the file is removed afterwards |
| Claude CLI: switch / best | `claude.cli.switch` = `--switch <L> --no-usage`; `claude.cli.best` = `--switch best --no-usage` |
| Claude app: save login / switch | `claude.app.capture` = `claude-app-rotator.ps1 --capture <L>`, refused with a message while the app runs; `claude.app.switch` = `--switch <L> --relaunch` (the page asks first); `claude.app.best` picks from the dashboard's numbers |
| Codex: add / switch / best | `codex.add` opens `codex login` in a visible console with `CODEX_HOME` set to a NEW home folder (an existing seat is never logged over; the sign-in lives in `homes\.pending\<name>`, and pressing it again on a name whose sign-in was abandoned before it saved a login reopens the window there, while a saved one says to press Check login), `codex.check` and `restore` (provider `codex`) refuse a login already saved as another seat or one whose account cannot be read; `codex.switch` = `codex-app-rotator.ps1 --switch <L>`; `codex.best` (switches only when the seat in use is used up or has less room than the best other seat; refused when the seat in use has no reading) |
| Gemini, xAI (Grok), Kimi | **No seats.** Each has a tab (unless the main page hides it as signed out, or does not list it because it is not installed) that says seat switching is coming in a later update; every seat action naming one of them (capture, switch, best, remove, restore, address, weight, including the old `cred.*` names) is refused with 400 "isn't available yet" before anything runs, and changes no file. Kimi keeps `cred.signin` (opens `kimi` in a visible console; shown when Kimi is installed and its tab is shown, which it is not while Kimi has no signed-in account: then sign in by running `kimi` in a terminal), Muse keeps `muse.login` (likewise not shown while Muse is signed out: then run `muse login` in a terminal). The page shows no sign-in status for these three: their usage and sign-in problems are on the main dashboard, from each provider's own reader |
| Remove / restore a seat | `remove` MOVES the seat to `<store>\.removed\<label>-<UTC stamp>` (never deletes; the seat in use is refused; Claude moves its app and CLI folders together and undoes the first move if the second fails); `restore` moves it back, refused if the name is taken |
| Display address, weight | `set.email` (Claude only: `email.txt`), `set.weight` (Claude and Codex: `seatWeights` in `rotator.local.json`, other keys kept) |
| Automation | `task.set` runs `schtasks /Change /TN <name> /ENABLE or /DISABLE` for the listed tasks only (auto-rotate, app-history sync, app-seat keepalive, Codex keepalive, rotate proxy); `proxy.restart` ends and runs the proxy task; `auto.resume` creates or removes `~\.claude-cli-accounts\.auto-resume-off`, which `Ping-ActiveSessions` in `claude-cli-account.ps1` checks; `keepalive.status` runs `claude-app-seat-keepalive.ps1 -Status` |

**Designed, not built.** Switching between saved logins for Gemini, xAI (Grok) and Kimi (issue #36), and a "Sync Claude app history" button in Settings plus a sign-in status for those
three providers (issue #38). None of it is in the Settings panel today. Muse has no seats either: the dashboard only reads its login, to show the account's address.
Automatic rotation stays Claude and Codex only. The Claude app-seat switch still runs the history sync by itself (see "Desktop app session history").

## Keeping the install in sync (`rotator-sync`)

The folder the rotator runs from and this repo's `windows/` folder must hold the same files. The one rule:
**edit on a repo branch, merge it, then run `rotator-sync --pull`.** A change made directly in the live
folder shows as a difference until the repo has it; `--pull` replaces it (after a backup). Running straight from
the clone's own `windows/` folder is the exception: there `git pull` updates the files and `--pull` is refused.

Machine-specific values stay out of the scripts so the same file runs live and sits in the repo. Copy
`rotator.local.example.json` to `rotator.local.json` (git-ignored) in the live folder and fill it in:
`heartbeatRepo` and `hostId` (used by `app-seat-publish.ps1` and `claude-cli-account.ps1`; they default to
the example placeholders), `repoClone` (a local clone of this repo, used by `rotator-sync`) and, only if
the live folder is not where `rotator-sync.py` sits, `liveDir`. Extra shell functions that must not be in
the repo go in `rotator-functions.local.ps1` (git-ignored), which `rotator-functions.ps1` dot-sources if it
exists.

**Two machines, one app seat each (agent-dashboard #98, #99).** The CLI never sits on, and never rotates onto, a seat a Claude
desktop app is on: this machine's own app seat and, when published here, the other machine's. The watcher moves a CLI that is on one
off it like a cap would (no session ping), on every platform, to the least-used usable seat even when every other seat is at 85-99% (the CLI never shares an app seat; an explicit `--switch` onto one is normally undone at the next tick, unless the 3-per-10-minutes rate cap is active or no other seat is usable). `rotator.local.json` `"appSeatPeers": ["user@host"]` (laptop only,
machine-local, ssh key auth) makes `app-seat-publish.ps1` (task `Claude app-seat heartbeat`, every 5 min) do both directions over the
laptop's outbound ssh: it writes the laptop's app seat to `~/.claude-app-seats/.peer-app-seat` on the peer, and **pulls** the peer's
app seat (the lifted `Get-AppSeatLabel`, run by `pwsh` on the peer) into the same-named file here, because the laptop's sshd is off
and a peer cannot push to it. Both machines read that file with `Get-PeerAppSeatLabel`, the same parse and 15-minute staleness rule
as the box's GitHub heartbeat (`Get-PublishedAppSeat`); a stale or missing answer keeps the last known seat excluded and is logged once. If the peer is gone for good, delete `~/.claude-app-seats/.peer-app-seat` to stop excluding its last seat.

| Command | What it does |
|---|---|
| `rotator-sync --check [--quiet] [--fetch \| --no-fetch]` | Fetches the clone (at most every 6 h; `--fetch` forces the fetch, which is what Settings' Check now uses; `--no-fetch` never fetches and compares with the clone as it is, which the dashboard's recovery check after a timed-out update uses). When a fetch cannot reach GitHub (any fetch: `--fetch`, `--pull`, or the dashboard's own 6-hourly check) the drift file says `fetchFailed`, with `fetchError` (short, credentials, token and password values and the home folder removed) and `fetchFailedAt` (the latest failed attempt, updated on every failure), and Settings reports that instead of \"Up to date with GitHub\"; a recorded failure makes the next check fetch again whatever the 6 h interval says, and a successful fetch clears it. An interrupted update's journal is rolled back first, and a journal with no swap left to undo is deleted with a line saying so ("it was removed" only when the delete worked; a journal that a running update still holds is reported as "held by a running update; not recovered"; so no line means there was no journal). Then it compares every file under `windows/` at `origin/main` with the live folder, ignoring CRLF/LF and a UTF-8 BOM. Lists `differing` and `missing-live` files; files only in the live folder and `rotator.local.json` / `*.local.*` are ignored. Exit 1 if anything differs. Also records `serverBlobs` in the drift file: the git blob ids of `usage-history.py` and `dashboard_settings.py` at the compared commit (null for one the commit does not have; `--pull` records them for the commit it installed). Writes `~/.claude-cli-accounts/.rotator-drift.json` (`--state` names another file; the dashboard's background check passes one under `QUOTA_STATE_DIR` when that is set, so a manual `--pull` then does not update its banner until the next check). |
| `rotator-sync --pull` | Copies every differing or missing file from the ref into the live folder, first saving each overwritten file as `<name>.bak-sync-YYYYMMDD-HHMMSS`. When it replaced any, it then prints `rotator-sync: replaced files were backed up as <name>.bak-sync-<stamp>` (a line for a person reading the output or the log; the dashboard finds the backup to name by comparing bytes with the running code, not from this line). Never touches `rotator.local.json` or `*.local.*`. All or nothing: every new version is first written to a temporary sibling (nothing live is touched yet), then each is backed up and swapped in; if any swap fails, every file already swapped is put back and every added one removed, and the failure is reported (exit 1); a file that could not be put back is listed in that report like in the recovered-interrupted-update line, each with its own backup (`usage-history.py (from usage-history.py.bak-sync-<stamp>)`), an added one as `(added by the update: delete it)`. Added files go in before changed ones, and the plan is journaled in the live folder (`.rotator-sync.pull-journal.json`) before the first swap, so a pull that is killed mid-way is rolled back by the next `--pull` or `--check` ("recovered an interrupted update"), whichever `--state` that run was given. The journal's lock is the live folder's too, so a second `--pull` on that folder stops ("another update is running") whatever `--state` it was given, and the dashboard's background `--check` sees and recovers a manual pull's journal. A journal that outlives its pull is judged by one question, whether every swap happened: when no planned file still has its `.tmp-sync` copy the update finished, and the next `--check` or `--pull` only deletes the journal (a failed delete is retried three times, then a warning and exit 0) and restores nothing; otherwise it rolls back. A rollback decides which swaps happened from every `.tmp-sync` before it restores anything, and removes those `.tmp-sync` copies only after every file is restored, so a rollback that is itself killed is finished by the next run. Each file is restored by copying its backup to a `.restore-sync` sibling and renaming that over the live file, so a kill mid-restore never leaves a truncated live file (a leftover `.restore-sync` is removed by the next rollback). A `--pull` that finds its journal still there after that recovery (it could not be deleted) stops before staging, says which file to delete by hand, and exits 1. A `--pull` first removes any `.tmp-sync` file a killed run left. It resolves the ref to one commit after fetching and installs exactly that commit. One lock spans the whole run (recovery, staging, install), so a second `--pull` stops with "another update is running; nothing was changed". If it replaces `usage-history.py` or `dashboard_settings.py`, it says to restart the dashboard by re-running `usage-app-install.ps1` (it stops the running dashboard, wherever it was started from, and starts it again; the `Claude usage dashboard` scheduled task is the one it registers), since the server keeps the old code until then, and to reload open dashboard windows. If it replaces only `usage-dashboard.template.html`, `usage-sim.js` or `settings.js`, it says the page is updated (reload open dashboard windows) and to restart only if `usage-history.py` or `dashboard_settings.py` changed in an earlier pull and the dashboard was not restarted since. If it replaces `claude-rotate-proxy.py` or `rotator_access.py`, it says to stop the running rotate proxy (the `Claude rotate proxy` scheduled task), which imported them at start; the task relaunches it within a minute. If it replaces `usage-app-install.ps1` (not when it only adds it), it says to re-run it if the dashboard is installed (a re-run keeps the task's port and state folder; `-Port` and `QUOTA_STATE_DIR` only change them), since the dashboard task keeps the settings it was registered with. When the live folder is the clone's own `windows/` folder (or anywhere inside the clone), `--pull` is refused and `--check` says to use `git pull` and reports no drift. A journal that cannot be read is left in place with a warning, and `--pull` stops on it until it can be read again or is deleted by hand. |
| `rotator-sync --selftest` | Runs the built-in checks in a temporary repo. |

Options: `--repo <clone>`, `--live <folder>`, `--ref <ref>` (default `origin/main`). The usage dashboard shows
"Update available from GitHub (N files differ)" when `.rotator-drift.json` lists any file (the check runs every 6 h), and updates itself:
- **Automatic.** `autoUpdate` in `rotator.local.json` (default on; `false` turns it off). Once the check finds a difference and no refresh, switch or reset is running, the dashboard runs `rotator-sync --pull` itself (`Store.auto_update`; the same all-or-nothing pull with its journal and backups, run as a subprocess). If that fails, the same files are not tried again by themselves for 6 h and the page says why; an update whose new server code crashed at start is held back while GitHub's server files are those (see Restart).
- **Update now.** The banner's button (`POST /api/update`) does the same on demand; with `autoUpdate` off it is the only way. A pull still running after 300 s is killed; the dashboard then runs the journal recovery (`rotator-sync --check --no-fetch`) and says "The update did not finish (TimeoutExpired)" with that check's lines about the journal and any files to restore by hand, or, with none, that it is not known whether any file was replaced (it never says nothing was changed: a pull killed after its last swap leaves no journal either). The killed pull's own output and the recovery output are in `.usage-app-log.txt`.
- **Restart.** When one of the dashboard's server files (`usage-history.py` or `dashboard_settings.py`) was replaced, the running server starts its replacement FIRST (the same interpreter and arguments, plus `--wait-port 40` and `--ready-file`, detached from the old process and asking to leave the task's job object with `CREATE_BREAKAWAY_FROM_JOB`; a job that forbids breakaway refuses, and the server is then started without the flag and the log says so). The new server writes the ready file once it has built its state and icons, just before it binds, and the old server waits up to 90 s for that file. If the new server ends first, or is not ready in 90 s (it is then stopped), the old server stays up and logs why; once the file is there the old server lets go of the port and exits, and the new server takes it over (on Windows the server binds without SO_REUSEADDR, so a second server cannot take a port that is in use). The page asks for the new build and reloads itself: Update now waits for `serverBuild` in `/api/data` (a short hash of the server code alone) to change, and the page's own once-a-minute poll reloads when `build` (which also covers the page files) has changed and `serverStale` is false, or when `serverBuild` has changed (the server itself has restarted), whatever `serverStale` says. `serverStale` is true while an update is installing, while its restart is on the way or has failed, and while the server files on disk differ from the ones the running server loaded; so a page that sees new page files is never run against the old server, and a page-only update (no restart) reloads the page at the next poll once the update has finished. Afterwards the banner says "Updated to <commit>" for ten minutes, or, when the update left steps to do (restart the proxy, re-run the installer), lists them and stays until it is dismissed or the next update replaces it (Settings > Updates lists them too). A change to the page files only needs no restart. If the restart fails, `/api/data` and Settings show \"Installed, but the dashboard could not restart itself: ...\" at once (the served update state is refreshed on every outcome, not at the next 5-minute rebuild; each Update now answer carries an `attempt` id, and the waiting page ignores a failure that belongs to an older attempt), and pressing Update now retries the restart; when the new server was started but stopped before it was ready (the new code itself crashes) the text says so instead (\"Installed, but the new dashboard code did not start: ... The old one is still running, and automatic updates will skip this version. Until you go back, the dashboard will not start at your next sign-in. See .usage-app-log.txt. To go back, restore usage-history.py from usage-history.py.bak-sync-<stamp>.\", naming, for each server file whose content on disk is not what the running server loaded, the `<file>.bak-sync-*` backup in the live folder whose content IS what the running server loaded, found by comparing the bytes, not by name or date: after two crashing updates in a row the newest backup is a copy of the first crashing code, and the advice still names the one that holds the working code; a file with no such backup gets \"no saved copy matches the running usage-history.py; restore the copy of usage-history.py this dashboard is running (for example from your rotator clone: git show <the commit you were running>:windows/usage-history.py)\" (the running commit is not recorded, so the text cannot name it); when no server file differs from the running code the text says \"Nothing needs restoring: the server files on disk already match the running code.\" instead of listing files, and leaves out the sign-in warning; and the text always ends with \"If the update also replaced the page files (usage-dashboard.template.html, settings.js, usage-sim.js), restore each from its newest .bak-sync copy (after two failed updates in a row, the one before it).\", because whether the pull replaced page files is not known there (one stamp per pull: after two failed updates in a row the newest page-file copy is from the second, so the text says to take the one before it). The way back is worked out when it is told, from the files on disk; the hold does not store it) and does not advise re-running the installer, which would stop the working server and start that code again. That update is also recorded as a held-back bad one, keyed on the CONTENT of the server files and not on the commit: the record carries the git blob ids of `usage-history.py` and `dashboard_settings.py` at the commit that was installed (the drift file's `serverBlobs`), and automatic updates do not install again, however long after, while GitHub's server files have those ids. A later commit that leaves both files alone is therefore still held (so the next unrelated merge does not put the crashing file back over the one you restored), and one that changes either file is installed (with a drift file or record from before `serverBlobs`, the commit decides, as before). The hold is visible on the page: the banner's Details and Settings > Updates say \"Automatic updates skip this version: its new dashboard code did not start on <date>. Update now installs it anyway.\" instead of \"It installs by itself ...\", and Settings labels the commit \"Last installed (did not start)\" rather than \"Installed commit\" while it is held. Update now still installs it and retries. The hold (`update_hold` in the provider cache) is cleared by an update that installs different server files, and by a server running the held code once it has started (a retry that works, or the next sign-in: the server checks at its start and again at every automatic-update check, so a clear that could not take the cache lock is retried); a retry that does not start keeps it, as does a failed Update now. A new server that was only not ready in 90 s is not held back and gets no advice to go back (it may be a slow start on a busy PC): the text says \"Installed, but the new dashboard did not become ready in 90 s (new code, or a slow start on a busy PC); the old one is still running. See .usage-app-log.txt; Update now tries the restart again.\" While that failure stands the server stays `serverStale`, so a page-only update does not reload the page until the server has restarted. Limit: after a self-update the running server is the replacement, not a child of the scheduled task, so Task Scheduler's Stop is not expected to stop it and the task shows Ready while it serves (Task Manager does, and the next logon starts the task as before). The server therefore records itself in `.server-pid-<port>` (`{"pid", "started", "port"}`, in the state folder, one file per port; removed when it exits cleanly) and names its pid in the `X-Server-Pid` header of its `/api/data` answers. `usage-app-install.ps1`, on a reinstall and on `-Uninstall`, stops the task and then every process whose command line is `usage-history.py` with `--serve` and `--port <the port>` (found by command line, so also a server started before the record existed or a replacement still starting; stopped by pid, never by name, with up to 10 s to exit); on a reinstall, Python, pythonw and the icons are checked first (a failure there stops nothing), and after the stop it waits up to 10 s for the port to be free (any local address); if a server will not end, or something still listens on the port, it starts the existing task again, replaces nothing and says so, naming the pid; only when both have worked does it replace the task, and after starting it checks that the server answering `/api/data` is the pid in `.server-pid-<port>`. A reinstall keeps the existing task's `--port` and `--state-dir` (a task still under the old name, "Claude usage history", counts when there is none under the new one) unless `-Port` is given or `QUOTA_STATE_DIR` is set; the installer only reads `QUOTA_STATE_DIR`, it never sets it in the session that ran it. `-Uninstall` fails, and removes nothing, when a dashboard will not end. To restart the dashboard after an update, re-run the installer rather than Task Scheduler's Stop and Start. Whether Task Scheduler ends the task's job, and so the replacement, when the task's action process exits has not been checked on Windows. The ready-file restart has not yet been run end to end on Windows (only its parts are tested in CI), so check the first self-update on the PC.
- **Never in a git checkout.** A copy of the dashboard that sits in a git checkout (its folder or the one above holds `.git`: a clone or a worktree) is not updated by the dashboard, by either route: `git pull` is its update (`in_checkout`). `rotator-sync` alone only refuses its own clone, and would replace a developer's other worktree with GitHub's files.
