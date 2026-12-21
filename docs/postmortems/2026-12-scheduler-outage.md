# Post-mortem: the Studio scheduler started nothing for 42 hours (2026-12-14 to 2026-12-16)

Written 2026-12-21 by Jordan Koch (via Claude). All times are local (PST).
Every statement below is taken from a record that still exists; where no record was found, it says so.

## Summary

The scheduler on the Mac Studio (`com.nova.scheduler`, 196 tasks) started its last run at
**2026-12-14 18:40:53** and its next one at **2026-12-16 12:56:19**: 42 hours 15 minutes.
It was stopped in an orderly way, and every restart attempt by launchd then died in the first second
because the interpreter it is launched with could no longer import `yaml`.

The outage was detected within two minutes and reported about 2,600 times. Almost all of it was filed as
tickets in the digest channel. Seven posts did reach the alerts channel during the second night; the
scheduler came back 3 hours 53 minutes after the last of them. Nothing that behaved like a page went out.

A second, shorter gap in the same month (2026-12-06 15:02:21 to 2026-12-07 16:58:59, 25 hours 57 minutes)
is listed at the end. Its cause was not found.

## Timeline

| When | What | Source |
|---|---|---|
| 2026-10-22 | The same failure almost happened: a Homebrew run installed `python@3.15` and linking it moved the unversioned `python3` to an interpreter without Nova's packages. `nova_python_guard.py` was added to run hourly and put the link back. Its header says the next scheduler restart "would have left the whole scheduler dead". | commit `4f2fbe7`, script header |
| 12-07 22:22 to 12-08 07:25 | `python_guard` fails 10 runs in a row. Each failure is an ssh timeout to one other Mac in the fleet, not a problem on the Studio. | `scheduler_runs`, `telemetry.events` |
| 12-08 07:26:04 | The scheduler quarantines `python_guard` ("unscheduled until scheduler restart"). The notice is level info and is suppressed. The guard does not run again until 12-16 13:54. | `telemetry.events`, `scheduler_runs` |
| 12-10 03:04:21 | `python@3.15` (3.15.3) is installed and linked on the Studio. | Homebrew keg and link timestamps |
| 12-10 03:05 onward | Scheduled tasks start failing with `ModuleNotFoundError` (`journal_publish_check`, `face_recognition`, `article_watchdog`, 11 failures each by 12-14). The running scheduler keeps working: it resolved its interpreter when it was launched. | `scheduler_runs.error_tail` |
| 12-14 18:40:53 | Last run started by the Studio scheduler. | `scheduler_runs` |
| 12-14 18:40:54 | The scheduler posts "Nova Scheduler stopped", which it only does on its orderly shutdown path. | `telemetry.events` |
| 12-14 18:41 to 12-16 12:55 | launchd (KeepAlive, 10 s throttle) relaunches it. Every launch logs `pyyaml not installed` and exits: 12,752 consecutive lines, one every 11.9 s on average, which is the whole 42 hours. | the scheduler's log on the Studio |
| 12-14 18:42:38 | `nova_core_liveness` raises "Keystone DOWN: Scheduler" and "Keystone health 'Scheduler' = down", level critical, and repeats both every 2 minutes until 12-16 12:54 (1,263 each). | `telemetry.events` |
| 12-14 19:43 onward | `nova_blood_test` raises "IMPOSTOR: scheduler passes its liveness check but failed the blood test" 85 times. All suppressed. | `telemetry.events` |
| 12-14 20:56 to 12-16 09:02 | `nova_service_down_watch` raises "SERVICE DOWN: scheduler on mac-studio" at 2.3 h, 14.3 h, 26.3 h and 38.4 h. All suppressed. | `telemetry.events` |
| 12-15 23:00 to 12-16 09:02 | Seven of the core-liveness alerts are posted to the alerts channel. The other 79 delivered ones went to the digest channel. | `telemetry.events.channel` |
| 12-16 08:09 onward | The backup monitor reports missed backups: `studio_state_backup`, `pg_backup`, both `pg_dump` jobs, `nas_localdiff_reverse`. | `telemetry.events` |
| 12-16 12:52 to 12:55 | An interactive maintenance session notices the stopped tasks, finds the interpreter, points `python3` back at 3.14 (link rewritten 12:54:52) and restarts the job. | `claude_actions`, link timestamp |
| 12-16 12:55:13 | "Nova Scheduler Started". First run 12:56:19. | `telemetry.events`, `scheduler_runs` |
| 12-16 13:01 to 15:12 | One more stop and start (13:01:35 / 13:01:38), then quiet stretches of 46, 27 and 23 minutes while the backlog ran. | `scheduler_runs` |

## Cause

What the evidence shows:

1. **Why it could not start.** `python3` on the Studio pointed at an interpreter without `yaml` from
   2026-12-10 03:04. The scheduler's launch agent names that unversioned path. This is the latent fault
   recorded on 2026-10-22.
2. **Why the guard did not repair the link.** The guard had been quarantined two days earlier, after ten
   failures that had nothing to do with the Studio: it checks every Mac in the fleet in one run and exits
   non-zero when any one of them does not answer ssh.
3. **Why launchd did not help.** KeepAlive restarted the job 12,752 times. A restart cannot fix a missing
   module.

What is not known:

- **What stopped the scheduler at 18:40:54 on 12-14.** It shut down in an orderly way, so something asked
  it to. There was no reboot (boots: 11-28 and 12-18), no commit in that hour, and no command recorded in
  `claude_actions` in that minute. The unified log still covers that second and holds nothing from launchd
  or about the job; launchd's own log file has rotated away. Big Brother can restart the scheduler on a
  stale heartbeat; no record shows that it did.
- **What ran Homebrew at 03:04 on 12-10.** The weekly auto-update job's log ends on 10-11. The time falls
  inside the 03:00 batch; `nova_cinc_daily` reported on pinned formulae at 03:00 to 03:06 that night, but
  nothing shows that it called `brew`.
- **Whether the Bluetooth monitor's three days without BLE devices (12-15 to 12-18) had the same root.**
  Not investigated.

## Why it was not noticed

Detection worked. Delivery did not.

1. **The page rule filed it as a ticket.** Since 2026-10-15 a page needs an SLO burn, Tier-0 impact (the
   database, the memory server, the gateway and chat path) or house impact. "Scheduler" is none of these,
   so `nova_alert_triage` logged every core-liveness alert as `ticket (RULE C): no SLO / Tier-0 / house
   impact`. From the third hour its reasoning also read "a history of N fires in 14 days with no real
   incidents": the alert's own repeats counted as proof that it was normal.
2. **The staleness check could not see it.** `nova_component_metrics` gave the scheduler a 600-second
   freshness limit on `max(started_at)` over the whole of `scheduler_runs`. Two schedulers write that table
   (the Studio's and nova-core's, both with the same `sched_host` label). nova-core kept starting about 600
   runs an hour, so the recorded age never exceeded **2.3 seconds** during the outage.
3. **That check was red anyway, and had been for eleven weeks.** From at least 2026-10-01 until 12-17 14:39
   the scheduler row in `telemetry.nova_components` read `up=0, healthy=0, "proc alive, port down"`
   (108,398 rows): the collector ran on nova-core and could not reach the Studio's status port.
4. **Nothing read that table except dashboards.** No script turned an unhealthy component into a
   notification.
5. The check did run from another host and another scheduler. "The watchdog died with what it watched"
   was the first guess, and it is not what happened.

## What changed (2026-12-21)

- **`scripts/nova_scheduler_silent.py`**, run every 2 minutes by a systemd timer on nova-core
  (`deploy/systemd/nova-scheduler-silent.{service,timer}`), outside both schedulers. For each scheduler it
  reads the newest `started_at` among the tasks only that scheduler runs. Over 20 minutes without a start
  it sends a critical notification that declares `impact: jordan`, which the page rule pages on; it repeats
  at most once per 6 hours. 20 minutes clears the longest quiet stretch of a normal day (17.5 minutes, the
  03:00 batch). Replayed against the outage (`--dry-run --as-of`), it reads silent from 19:01 on 12-14, twenty minutes
  after the last start.
- **`scripts/nova_component_metrics.py`**: the scheduler row now reads the watchdog's result for the
  Studio instead of the shared table, and a component that stays unhealthy for 3 cycles is reported through
  `nova_notify`. The same change gives the memory server, the LLM backends, the HomeKit bridge and the
  Bluetooth monitor a real check each.
- **`scripts/nova_llm_ping.py`**: a server that lists its models but returns no completion is reported as
  `deaf`, apart from `down`.

## Still open

- The page rule is unchanged: "Keystone DOWN: Scheduler" from core-liveness would be ticketed again. Only
  the new watchdog pages. Whether the other keystones should declare an impact is Jordan's decision.
- `nova_python_guard.py` can still be quarantined by one unreachable Mac, and was again on 12-17 07:17.
  The local check should not fail because a remote host is down.
- The scheduler's launch agent still names the unversioned `python3`.
- Both schedulers still write the same `sched_host`. The watchdog tells them apart by task set.
- What stopped the scheduler on 12-14, and the whole of the 12-06 gap below.

## The earlier gap: 2026-12-06 15:02 to 2026-12-07 16:59

The Studio scheduler posted "stopped" at 12-06 15:02:25 and "Started" at 12-07 16:57:16 (and again at
17:08:53); no Studio-only task started in between. The scheduler's log holds no `pyyaml` lines for this
period and `python@3.15` was not yet linked, so this was a different mechanism. A clean stop with no
restart attempts is what an unloaded launch agent looks like, but no record confirms that. Cause unknown.
The new watchdog would have paged at 15:23.
