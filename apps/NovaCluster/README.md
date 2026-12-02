# Nova Cluster (Mac + iPad + iPhone + Apple TV)

**Version 1.7.0 (build 12)** · macOS 14+ · iPadOS 17+ · iOS 17+ (iPhone) · tvOS 17+ · SwiftUI · xcodegen

Nova Cluster is a live view of what every machine in Nova's cluster is doing with its language
models, and what that work turns into. Each machine's Ollama and llama.cpp traffic arrives from
Nova's hub every 2 s: the models in memory, the requests being served right now, and the finished
requests. So does the minions' reading work: current jobs, tonight's works and lessons, episodes
transcribed, and the latest lesson. The app only displays this data. It never computes or writes
anything back. Since 1.1.0 it also contains [Nova Minion](../NovaMinionPad/): the lesson
constellation is its third view, so one app shows the traffic and what the traffic turns into. Since 1.3.0 a
fourth view, **Games**, shows live play on the Nova Games platform (redesigned in 1.4.0 as a wall display).

There is one multiplatform xcodegen project with two app targets that share every source in
`NovaCluster/`. Platform-specific code sits behind `#if os(iOS)` / `#if os(macOS)`.

| Target | Platform | Bundle id | Product |
|---|---|---|---|
| `NovaClusterMac` | macOS 14+ | `net.digitalnoise.NovaCluster` | `Nova Cluster.app` |
| `NovaClusterPad` | iPadOS 17+ | `net.digitalnoise.NovaClusterPad` | `NovaCluster.app` / `.ipa` |
| `NovaClusterTV` | tvOS 17+ | `net.digitalnoise.NovaClusterTV` | `NovaCluster.app` (Apple TV, 1.1.0) |
| `NovaClusterTests` | macOS 14+ | `net.digitalnoise.NovaClusterTests` | XCTest bundle (not hosted in the app) |

## Features

### Every machine shows its LLM job and its core purpose (both views)

Each station label on the map and each machine card on the dashboard always carries two lines.
The lines have a fixed height, so the layout never moves when the text changes:

1. **▸ LLM job.** This is the hub's `llm_job.text`: the job that sent the request now running on this
   machine's LLM. Examples are `nova_notifier @ mac-studio → qwen3:8b · generating 52 tok`,
   `reading: <work>` and `transcribing (whisper): <episode>`. When nothing is running it shows
   `Idle · last: … · 4m ago`, `Idle · 2 models loaded`, `No LLM on this node` or
   `Silent · probe last heard …`. The hub names jobs from `minion_activity` and from the probes'
   connection tables (script and app names only). The app never guesses a job. A busy slot whose
   caller can't be matched says `caller not identified`. An older hub with no `llm_job` field falls
   back to what the snapshot itself shows.
2. **Core purpose.** This comes from `minion_nodes.purpose` in PG, for example
   `PG standby · Mosquitto · embeddings`. The machine's name includes its alias too, as in
   `mac-studio (nova-core8)` (`minion_nodes.alias`). To change either, run an `UPDATE minion_nodes …`.
   The app picks up the change on the next poll.

All hub text is treated as data, not markup. It is reduced to one clean line: control characters
and bidi overrides are removed and the length is capped at 240 characters. Long lines are truncated.
To see the full text, hover over it (Mac), tap a station on the map (both platforms), or long-press a
dashboard card (iPad).

### Five views

Tap the wordmark to step through **Cluster Map → Dashboard → Constellation → Games → Folding@home**. On the Mac you can also use
**View › Cluster Map (⌘1) / Dashboard (⌘2) / Constellation (⌘3) / Games (⌘4) / Folding@home (⌘5)**, or
`novacluster://view?mode=map|dashboard|constellation|games|folding`. The app remembers your choice (`view.mode`).

#### Cluster map (`NOVA · CLUSTER`)

| Area | Shows |
|---|---|
| Hero (top left) | **Tokens today** across the cluster, shown as a rolling odometer. Between polls it ticks up at the live `tok_s_total` (decode + prefill), and at each poll it eases to the hub's figure. It never counts backwards, except at the daily reset, and it extrapolates at most 3 s past the last poll. The cluster's tok/s sits beside it and the all-time total sits under it. |
| Header tiles | LLM traffic: machines live, models loaded, model memory (GB), active requests and requests/min. Minions tonight: works, lessons, episodes transcribed (+ audio hours), and works still to read (+ ETA). |
| Map | mac-studio (Nova's hub) sits at the center and the other machines sit on a ring, Macs first. **Moons** are loaded models: size shows memory, color shows model family (legend at the bottom), and a hollow moon runs on the CPU. The hub splits its models across two rings. When a slot is busy its moon pulses. Prefill draws a filling amber arc (`prefill 46%`) and generation draws a spinning ring with the decoded count (`▸ 1,090 tok`). Flowing dashes run along a busy station's spoke. When a request finishes, a spark bursts at the station and a comet flies back to the hub, sized by prompt + decoded tokens. The hub's own requests send out a shock ring. |
| Stations | ● marks a minion. Its ring shows its state (solid = dedicated, dashed = idle, dotted = away), with a state badge, its current job (`› reading: …`, `› mapping: …`, `› transcribing: …`) and its tonight figures (`tonight: 96 works · 156 lessons` / `4 episodes · 1.6 h`). ◆ marks a service node (a plain LLM box) with a `FAST POOL` / `EMBEDDINGS` badge and its models. Every station shows chip · OS, RAM free/total · load, and tok/s · tokens today · req/min. A silent station (`live=false`) dims and shows `silent 42s`. |
| Hover / tap | On the Mac, hover over a moon. On the iPad, tap it. Shows the model, machine, GB (GPU or CPU), ctx, port and live slot progress. |
| Side panel | **Now generating** lists every busy slot, such as `qwen3:30b-a3b · nova-core10 · prefill 5,573/6,915` with a progress bar, or `generating 240 tok`. **Recent requests** shows the hub's finished-request log (model · node · prompt→decoded · age), with new rows sliding in. |
| Footer | The latest lesson the minions learned, which is what all the traffic is for. It steps through recent lessons every ~20 s. Also shows the model legend and either `live · 13:22` or `hub unreachable · last heard … · showing the last map`. |

#### Dashboard (`NOVA · DASHBOARD`, in Nova Minion's style)

- A **card per machine** across the top. Each card has the two fixed lines, live requests and
  minion jobs typed out terminal-style, loaded models, role · tokens today, and tonight's totals.
  On the Mac, hover over a card to see the full detail. On the iPad, long-press it (context menu).
- A **traffic starfield**: every finished request becomes a star in a drifting sky. Each machine's
  traffic forms its own constellation in that machine's hue. The hub comes first, and the same hues
  are used on the cards and in the legend.
- The **latest lesson** in large serif type, the tokens-today hero, and the cluster and fleet totals
  along the bottom.

#### Constellation (`NOVA · MINION`, Nova Minion folded in, 1.1.0)

| Area | Shows |
|---|---|
| Sky | Every lesson the minions learned is a star in the color of the machine that learned it (the same hues as the dashboard cards). Stars from the same work cluster and are joined by faint lines, over three slowly drifting parallax depths. New stars fade in; the star whose lesson is on stage gets a pulsing ring. Placement comes from the shared core in [`../Shared/`](../Shared/), the same code the Nova Minion screensaver uses, so a lesson sits in the same place on both. |
| Minion cards | One card per machine doing minion work: state dot (dedicated / idle / away / offline), tok/s, OS, `tonight:` totals, and up to three `reading:` / `transcribing:` lines typed out terminal-style. Mac: as many ~250 pt cards across as fit; iPad: 3 landscape / 2 portrait. |
| Lesson | The current lesson in large serif with `— from <title>`, kind · node · time. A brand-new lesson takes the stage at once; otherwise it steps through recent lessons every ~22 s. |
| Bottom | Machine legend and the fleet line: minions, works and lessons tonight, episodes transcribed, and the reading queue with its ETA. |

It reads the same `/cluster` poll as the other two views (no second hub client, no second token).

#### Games (`NOVA · GAMES`, 1.3.0; redesigned 1.4.0)

Little Mister, 2026-11-11: *"Can you pretty-up the games section of Nova Cluster. More stats about live game
play, please."* The Games view is a wall display of the Nova Games platform (Games DB `play` schema on core3,
read-only through the hub's `GET /games`; polled every 5 s, only while the view is on screen).

| Area | Shows |
|---|---|
| Header tiles | **Playing now** (pulses while someone plays) · **play time today** · **sessions today** · **play events / hr** · **win rate, 7 days** (W/L) · **game AI**: today's AI-written share of events that carry a `source`, else the cluster's game tok/s |
| Live tables | one card per live session (open, seen in the last 10 min): game accent colour + icon, MAC/WEB badge, who (leader / country, else player id), scenario · difficulty · game date · turn, a **ticking session timer**, actions, APM, events and events in the last 5 min, and the last event with its icon. GTNW adds a **DEFCON 5→1 pip gauge** (the current level glows) and an **approval sparkline** of the last 12 polls with the latest value and its change. Nobody playing: "Nobody's at the table", the last session and today's totals |
| Activity · last 60 min | Swift Charts bars, events per minute stacked by game, with a per-game legend, total and peak/min |
| Live feed | the newest 15 (wide) / 10 / 8 (phone) events across games, newest first, animated in: per-kind icon and colour (☢ nuclear strike red, treaty green, record gold, Nova's commentary violet, new game blue …), game, a `×N` count when one tick fired a burst, age; events under 10 s old are tinted |
| Today by game | per game: play minutes, sessions, events, best score, and a W–L ring |
| Last 7 days | stacked bars of play minutes per day per game, with the day's session count on top |
| Hall of fame | top 5 scores ever: medal, score, who, turns, outcome chip, date |
| Recent sessions | game, who, score, outcome chip (LIVE only when open and seen in the last 10 min, the live tables' rule; a stale open session is a muted LEFT OPEN; WIN / LOSS / COMPLETED / QUIT …), age |
| Game AI · relay · DB | AI-written vs template / fallback share bar, Casting Director's AI calls today and the last call, the game LLM work on the cluster now, the relay's counters, Games DB latency (or why it is down) |

**Layout.** Wide (Mac, iPad landscape, Apple TV: landscape with at least 1100 layout units) is three columns
— live tables, activity and today on the left; the feed in the middle; the week, fame, recent sessions and
system panel on the right — sized so the whole screen fits a 1080p TV and a 1440×900 Mac window without
scrolling (a frame test enforces it). Narrow (iPad portrait, iPhone) is one scrolling column with the tiles in
three columns. Nothing in the view takes focus, so on the Apple TV the wordmark stays the only focus stop.
`GamesLayout` (pure) picks the unit and columns; `GamesBoard` is the screen for one snapshot (tests render it).

**Older hubs.** Every 1.4 field is optional. A 1.3 hub still decodes: the tiles fall back (sessions today from
`games[].today`), and each missing panel says the hub doesn't send it yet.

```mermaid
flowchart LR
    subgraph Core3["core3"]
        GDB[("games-pg :5433<br/>play.sessions · play.events<br/>casting.ai_calls")]
        RL["relay :8088<br/>/healthz/relay/stats"]
    end
    subgraph Hub["nova_minion_hub (Studio :37590)"]
        CG["collect_games() every 10 s<br/>play_reader, TLS verify-full, Keychain pw<br/>live + stats · timeline · feed · today ·<br/>week · fame · ai_share (each its own try)"]
        CACHE["_EXTRAS['games'] cache"]
        GV["games_view()<br/>+ cluster LLM work for games"]
        EP["GET /games?node=…<br/>X-Minion-Token (viewer)"]
    end
    subgraph App["Nova Cluster (Mac · iPad · iPhone · TV)"]
        GM["GamesModel<br/>5 s poller while visible"]
        GS["GamesStats · GameStyle ·<br/>EventStyle · Defcon (pure)"]
        GB["GamesBoard<br/>tiles · live tables · charts ·<br/>feed · fame · system"]
    end
    GDB --> CG
    RL --> CG
    CG --> CACHE --> GV --> EP
    EP -- JSON --> GM --> GS --> GB
```

`/games` 1.4 payload (additive to 1.3's `db`, `live`, `recent`, `games`, `events`, `ai`, `relay`, `llm`):

| Key | Contents |
|---|---|
| `live[]` extras | `elapsed_s`, `apm`, `events_5m`, `events`, `last_event {kind, text, level, ts}`; GTNW: `defcon`, `turn`, `game_date`, `polls[]` (last 12), `difficulty` |
| `timeline` | `{minutes: 60, series: [{game, counts[60]}]}` events per minute, oldest first |
| `feed[]` | `{id, ts, game, kind, text, level, count}`; level is `bad`/`warn`/`good`/`gold`/`nova`/`start`/`info`; text is a human one-liner made by the hub |
| `today[]` | per game (Burbank day): `sessions, minutes, wins, losses, other, open, best, events` |
| `week` | `{days[7], rows: [{day, game, sessions, minutes}], wins, losses, sessions, win_rate}` |
| `fame[]` | top 5 scores: `game, who, score, outcome, at, turns` |
| `ai_share` | today: `ai`, `other`, `pct`, `sources: [{game, source, n}]` |
| `partial[]` | names of the parts that failed this pass (the rest still arrive) |

#### Folding@home (`NOVA · FOLDING`, 1.7.0)

The fifth view, full screen, from the same `/cluster` `folding` block (`NovaCluster/FoldingView.swift`):

| Area | Shows |
|---|---|
| Hero (top left) | The donor's points (or the team's, once `identity.team` is non-zero and the team has stats), counting up (eased, 1.8 s) on appear and whenever the score changes, with rank, work units and points this week. Before the first credited WU (the stats API 404s for the donor) it says **Awaiting first credit**, never 0. "Identity pending" until a donor name is set. |
| Node rings | One ring per node: WU progress, percent, PPD, ETA and project. Folding nodes get the pulsing atom and an orbiting "electron"; paused nodes their reason glyph (moon = night, brain = LLM, hammer = build, video = GPU busy …) and the partial WU ring in amber; offline or unreachable nodes are grey. Folding first, then paused, then offline. Tap a ring (not on tvOS) for the node's drill-down. |
| Totals (bottom) | Cluster PPD (counting up), folding / paused / offline counts, WUs today, and the three biggest "why paused" groups with their glyphs. |

Nothing on it is focusable on tvOS; it fits 1080p with 11 nodes in two rows. Every animation pauses with the view.

### Folding@home on every node (1.6.0)

Nova's cluster folds proteins for [Folding@home](https://foldingathome.org) when it is otherwise quiet.
Each node runs the official v8 client, paused and driven by `scripts/nova_folding.py` (night window 21:30–04:00,
GPU busy / winrec / big builds / LLM generating, memory guard, office-2 only while idle). The hub adds a `folding`
block to `/cluster` (and serves it alone at `/folding`); every field is optional and a malformed block is ignored,
so an older hub simply shows no folding. The app only displays it:

- **Cluster Map + dashboard machine cards:** a fixed-size glyph after the node's badge — a green pulsing atom
  with a work-unit progress ring while folding, a reason glyph while paused (moon = night window, video =
  GPU busy / winrec, hammer = build, brain = LLM, memory chip, person = user active, key = identity pending,
  hand = hold), grey when offline. Hidden when the client isn't installed. The label never changes height.
- **Drill-down:** a Folding@home section — state, the hub's reason, WU progress bar, project, PPD, ETA, CPUs,
  GPU/memory, install method and any blocker.
- **Dashboard strip** (above the totals; one line when wide, two or four when narrow): team, points, rank,
  work units today, PPD, folding/paused/offline counts and the biggest "why paused" groups
  ("Night window 21:30–04:00 · 9 nodes"). Before the donor identity exists it says *Identity pending* and still
  shows node status. While it is shown the lesson is capped at two lines, so a 1080p TV with eleven machines
  still fits. Nothing new is focusable on Apple TV.

### Machine drill-down and the UPS (1.1.0)

Tap or click any machine (a station or its label on the map, a dashboard card, or a minion card), or open
`novacluster://node?name=nova-core7`, and a sheet shows that machine:

| Section | Shows |
|---|---|
| Now | Its LLM job line and its core purpose. |
| Link | **Ethernet**: interface, up/down, negotiated speed and address. **Wi-Fi backdoor**: whether the KOCH_5G-2 fallback is up and its address (red if down, amber if the machine has none). **Route**: which interface traffic uses; amber when it's going over Wi-Fi (the cable dropped or was demoted). |
| Temperatures | CPU, GPU, NVMe and NIC (Linux; macOS needs root, so Macs show none). Amber at 85 °C CPU/GPU or 70 °C NVMe. |
| Power | The UPS the machine is on: load %, watts, charge, runtime left, and on line / ON BATTERY / LOW BATTERY. |
| Machine | Chip · OS · cores, memory and load, loaded models. |
| Last 10 jobs | Newest first: LLM jobs (`nova_journal @ mac-studio → qwen3:8b`), works read for lessons (📖) and episodes transcribed (🎙). |

**On the map** a ⚡ follows the name of every machine on a monitored UPS, and the bottom-left badge reads
each UPS: `⚡ MASTER BEDROOM UPS 20% load · 180 W · 100% · 28 min · on line`.

The data comes from the hub (`/cluster`): probe 1.2 on each machine reports the link and temperatures; the
hub reads the UPS from NUT and the job history from PostgreSQL in a background thread. Taps on a moon still
show that model's tooltip.

### Alert strip (1.1.0)

When anything on Nova's schedulers is wrong, a capsule appears at the top centre of every view:
`● 2 DEAD-LETTER · 3 FAILING  studio · media_reingest_minions: failed 5× in a row`. It steps through the
problems every 5 s; tap it for the full list with each task's last error. It is red when anything is
dead-lettered, quarantined or unreachable, amber for failing tasks or a scheduler-core leader that isn't
nova-core, and hidden when all is well.

The hub builds it every 30 s from both schedulers' `/tasks` (the Studio's, and the scheduler-core leader's by
DNS name from `leader_standby`), with `scheduler_runs` as the fallback when a scheduler doesn't answer:
**dead-letter** = quarantined or 10+ failures in a row, **failing** = 3+. Leader changes in the last 7 days
come from `leader_events`, which `nova_leader_wrapper.py` writes on every takeover (seeded with the
10-18 16:36 failover to nova-core3 and the 10-19 18:00 hand-back).

### "Just published" ticker (1.1.0)

Under the alert strip, a slim line steps through Nova's newest posts on nova.digitalnoise.net every 8 s:
`JUST PUBLISHED  🔍 Belief and Friends: Garments, Gospel Arbitration… · 19:13`. A brand-new post jumps to the
front. Click (Mac) or tap (iPad) to open it in the browser; only `https://nova.digitalnoise.net/…` links are
ever opened. The hub reads the last 4 days of newly added posts from the journal repo's git history on the
Studio (title, section, emoji, link, publish time), skipping posts that have since moved.

### Menu-bar item (Mac, 1.1.0)

A menu-bar item shows fleet health at a glance: `⬢ 10/10`, or `⚠ 9/10 · 2!` when a machine is silent or a
scheduler alert is up. Its menu lists machines live, the scheduler alerts, each UPS
(`Master Bedroom UPS · 20% load · 180 W · 100% · 28 min · on line`), the newest post, **Open Nova Cluster (⌘O)**
and Quit. Turn it off in Settings › Menu bar. While it shows, closing the window keeps the app running there.

It is a plain AppKit `NSStatusItem` + `NSMenu`, **not** a SwiftUI `MenuBarExtra`: a 1.1.0 development build used
`MenuBarExtra`, whose label lives in the app's scene graph; every update made SwiftUI rebuild the main menu and
the app beach-balled (2026-10-19). The item reads `MenuBarStatus`, an Equatable summary the poller updates at
most once per 2 s poll and only when something actually changed (a unit test pins the rate).

**Hidden = idle.** On the Mac the window shows only its background while it can't be seen (app hidden, window
minimized or fully covered): canvases and timelines pause and the polls change no views; the full view rebuilds
the moment the window is visible again. Polling continues so the menu-bar item stays current. Verified: a
120 s hidden run under `sample` had the main thread 99.6% idle with zero main-menu rebuilds.

### Kiosk mode (1.1.0)

For the iPad on its stand, a Mac in full screen, or the Apple TV: the app steps
**Cluster Map → Dashboard → Constellation → Games → Folding@home** every *N* seconds (default 60, 10–600 in Settings,
10–3600 by deep link).

- **Pause on touch.** Any touch (iPad), real pointer movement (Mac) or remote press (TV) pauses
  the cycle for two minutes, or for one interval if that is longer, so someone can study a view.
  Hover events caused by animation under a still cursor don't count.
- **Screen stays awake.** The iPad's idle timer is off while the app is in front (as before). On the
  Mac, kiosk mode holds a "Nova Cluster kiosk mode" display-sleep assertion, released when kiosk
  mode is turned off.
- **Turn it on:** Mac **View › Kiosk Mode (⇧⌘K)** or Settings › Kiosk; iPad long-press the wordmark ›
  Kiosk; or `novacluster://kiosk?on=1&interval=60`. The Apple TV starts in kiosk mode.
- The timing rule is `KioskPolicy` (pure, unit-tested); `ContentView` only runs it once a second.

### Resilience

- If the hub misses two polls in a row, the app shows the offline banner. It keeps drawing from the
  last snapshot.
- Every 30 s, the last good payload is cached in UserDefaults (`cluster.cache.v1`), so a cold launch
  shows the last map at once.
- Finished requests are de-duplicated by key. The first poll after launch only primes the list, so
  old traffic doesn't fire comets. New requests are spread across the 2 s interval (at most 24 per
  poll), so traffic reads as a steady stream rather than a pulse.

## Architecture

```mermaid
flowchart LR
    subgraph Machines["LLM machines (mac-studio, nova-core2…10)"]
        P["nova_llm_probe<br/>(Ollama / llama.cpp:<br/>loaded models, runners, slots,<br/>finished requests, connections)"]
        M["minions<br/>(heartbeat, now_reading,<br/>lessons, Whisper episodes)"]
    end
    subgraph Hub["Nova hub"]
        LLM["POST /llm<br/>probe samples, 1 s"]
        AGG["aggregate<br/>totals · today / all-time tokens<br/>events · llm_job · fleet"]
        CL["GET /cluster?node=…"]
        EX["extras thread (read-only)<br/>UPS via NUT · recent jobs + alerts via PG"]
    end
    NUT[("upsd on nova-core4<br/>Master Bedroom UPS")]
    NUT -- "TCP 3493, LIST VAR" --> EX
    SCH["schedulers /tasks<br/>Studio :37460 · core leader :37464"] --> EX
    LE[("leader_events<br/>(written by nova_leader_wrapper)")] --> EX
    JR[("~/nova-journal git history<br/>new posts")] --> EX
    EX --> CL
    PG[("nova_ops<br/>minion_nodes (purpose, alias)<br/>minion_activity · token usage")]
    P --> LLM --> AGG
    M --> AGG
    AGG <--> PG
    AGG --> CL
    subgraph App["Nova Cluster — Mac · iPad · Apple TV (shared SwiftUI sources)"]
        CM["ClusterModel<br/>2 s poller · cache · CometQueue · TokenTicker"]
        CFG["ClusterConfig<br/>UserDefaults + Keychain"]
        MAP["ClusterMapView<br/>Canvas 30 fps"]
        DASH["DashboardView<br/>cards + TrafficStarfield"]
        CON["ConstellationView<br/>lesson stars + minion cards"]
        DET["NodeDetailView<br/>link · backdoor · temps · UPS · last 10 jobs"]
        MBS["MenuBarStatus<br/>Equatable summary, poll-rate"]
        SIC["StatusItemController<br/>AppKit NSStatusItem (Mac)"]
        CORE["Shared/NovaConstellationCore<br/>StableHash · SeededRandom · LessonText · layout"]
        NL["NodeLines<br/>LLM job + purpose"]
    end
    CL -- "JSON, X-Minion-Token" --> CM
    CFG --> CM
    CM --> MAP & DASH & CON & DET
    CM --> MBS --> SIC
    CORE --> CON
    EX -. "games extras (core3 Games DB + relay)" .-> GE["GET /games?node=…"]
    GE -- "JSON, 5 s while the Games view is up" --> GAMES["GamesModel → GamesBoard<br/>(see the Games data flow)"]
    CORE --> SAVER["Nova Minion screensaver<br/>(Core Animation, own target)"]
    NL --> MAP & DASH
```

### Data flow per poll

```mermaid
sequenceDiagram
    participant T as Poll loop (2 s)
    participant M as ClusterModel
    participant H as Hub /cluster
    participant C as UserDefaults cache
    participant V as Views (map / dashboard)
    T->>M: pollOnce()
    M->>M: ClusterConfig.current (hub, node, Keychain token)
    M->>H: GET /cluster?node=<viewer> (3 s timeout, X-Minion-Token header)
    alt 200 + valid JSON
        H-->>M: ClusterSnapshot
        M->>M: ingestEvents → CometQueue (new finished requests only)
        M->>M: TokenTicker.update(today, all_time, tok_s_total)
        M->>V: publish snapshot (only if changed)
        M->>C: save raw payload (every ~30 s)
    else error / non-200 / bad JSON
        M->>M: failures += 1, keep the last snapshot
        M->>V: offline banner after 2 misses
    end
    V->>V: each frame: drain comets, read ticker, draw (no re-layout)
```

## Mac app

The app installs to `/Volumes/Data/Applications/Nova Cluster.app`, with a symlink at
`/Applications/Nova Cluster.app`. It opens a resizable window (1440×900 at first, minimum 1000×680,
hidden title bar, always dark) that supports native full screen. **⌘,** opens Settings (hub URL,
viewer node, token and live status). **⌘R** polls now. Closing the window quits the app.

The hub and node live in UserDefaults (`hub.url`, `hub.node`; the default node is `mac-studio-view`).
The token lives in the login Keychain (service `net.digitalnoise.NovaCluster`, account
`cluster-token`). To preconfigure without opening Settings:

```sh
defaults write net.digitalnoise.NovaCluster hub.url "http://<hub-host>:<port>"
defaults write net.digitalnoise.NovaCluster hub.node mac-studio-view
security add-generic-password -U -s net.digitalnoise.NovaCluster -a cluster-token \
  -T "/Volumes/Data/Applications/Nova Cluster.app" -w "$(cat <token-file>)"
```

The `-T` flag lets the app read the item without a Keychain prompt. The app is signed with the team's
Apple Development identity, so the grant survives rebuilds.

## iPad app

The iPad app runs full screen, in landscape or portrait. The screen stays awake while the app is in
front, and the status bar is hidden. **Long-press the wordmark** to open Settings (the token is kept in
this iPad's Keychain, this-device-only). The default node is `ipad-air`. To configure it from the Mac:

```sh
xcrun devicectl device process launch --device <udid> --terminate-existing \
  --payload-url "novacluster://setup?hub=http://<hub-host>:<port>&node=ipad-air&token=$(cat <token-file>)" \
  net.digitalnoise.NovaClusterPad
```

On first launch iOS may ask for Local Network access. Tap **Allow**.

## iPhone app (1.2.0)

The iOS target (`NovaClusterPad`, bundle `net.digitalnoise.NovaClusterPad`) is universal: the same app runs on
iPhone and iPad. The phone shows the same views at a phone-sized layout unit (`DeviceLayout.phoneUnit`,
0.62), in portrait or landscape:

- **Map:** the header stats stack in two rows. Station labels show only the name and state badge. **Tap a
  machine** for everything else (the drill-down sheet).
- **Dashboard:** machine cards in 2 columns (3 in landscape), and the grid scrolls inside the top half.
- **Constellation:** minion cards in 2 columns, and the grid scrolls the same way.
- The alert strip and "just published" ticker run full width, and the screens start below them.

The phone is the viewer node `iphone` (enrolled with `nova_minion_hub.py --enroll iphone --viewer`). Its token
is kept only in the Mac's Keychain, under service `nova-cluster-iphone` and account `cluster-token`. To set the
phone up from a paired Mac:

```sh
xcrun devicectl device process launch --device <iphone-udid> --terminate-existing \
  --payload-url "novacluster://setup?hub=http://nova-core8.digitalnoise.net:37590&node=iphone&token=$(security find-generic-password -s nova-cluster-iphone -a cluster-token -w)" \
  net.digitalnoise.NovaClusterPad
```

Off a phone, `DeviceLayout` returns exactly the iPad formulas (`Tests/PhoneLayoutTests.swift`).

## Apple TV app (1.1.0, Nova wish #60)

The same SwiftUI views as a wall display. It **starts in kiosk mode** (map → dashboard → constellation → games, 60 s
each). Siri Remote: **select** on the wordmark steps the view, **left / right** step back and forth (and pause
the kiosk for two minutes), **Play/Pause** opens Settings, and the dashboard and minion cards take focus (lift)
so a click opens a machine's drill-down. The default viewer node is `apple-tv`, enrolled on the hub as a
read-only viewer (its token is in the Studio's login Keychain, service `nova-cluster-viewer`, account
`apple-tv`). Configure it once from the Mac:

```sh
xcrun devicectl device install app --device <tv-udid> <dd>/Build/Products/Release-appletvos/NovaCluster.app
xcrun devicectl device process launch --device <tv-udid> --terminate-existing \
  --environment-variables "{\"NOVA_CLUSTER_HUB\":\"http://nova-core8.digitalnoise.net:37590\",\"NOVA_CLUSTER_NODE\":\"apple-tv\",\"NOVA_CLUSTER_TOKEN\":\"$(security find-generic-password -a apple-tv -s nova-cluster-viewer -w)\"}" \
  net.digitalnoise.NovaClusterTV
```

**Hub by name.** All three apps reach the hub by its DNS name (`nova-core8.digitalnoise.net`). App Transport
Security's local-networking exemption covers `.local` names and IPs only, so the Info.plists add an exception for
`digitalnoise.net` (plain HTTP, subdomains included) and nothing else.

## Configuration

Nothing network-specific is compiled in. The hub can come from any of these sources:

| Source | How |
|---|---|
| Settings | Mac: ⌘, · iPad: long-press the wordmark |
| Deep link | `novacluster://setup?hub=…&node=…&token=…` (missing fields keep their current value) |
| Environment on launch | `NOVA_CLUSTER_HUB`, `NOVA_CLUSTER_NODE`, `NOVA_CLUSTER_TOKEN` (`DEVICECTL_CHILD_…` / `SIMCTL_CHILD_…`) |
| View switch | `novacluster://view?mode=map\|dashboard\|constellation\|games` |
| Kiosk | `novacluster://kiosk?on=1&interval=60` |
| Drill-down | `novacluster://node?name=<node>` |
| Debug | `-demoBusy YES` marks a few slots busy (prefill + generating) to check the visuals |

## Security

- The token is stored only in the Keychain: the login keychain on macOS, and
  `kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly` on iOS. No secrets or hosts are in the source.
- The token is sent in the `X-Minion-Token` header, never in the URL (covered by a test).
- Hub strings are cleaned before display. Control characters and bidi overrides are removed and the
  length is capped, so a node's name can't spoof the layout.
- ATS allows only local networking (`NSAllowsLocalNetworking`). The Mac app uses the hardened runtime.

## Build

```sh
cd apps/NovaCluster
xcodegen generate                      # project.yml is the source of truth; never hand-edit the pbxproj

# Mac
xcodebuild -project NovaCluster.xcodeproj -scheme NovaClusterMac -configuration Release \
  -destination 'generic/platform=macOS' -derivedDataPath <dd> -allowProvisioningUpdates build

# Apple TV
xcodebuild -project NovaCluster.xcodeproj -scheme NovaClusterTV -configuration Release \
  -destination 'generic/platform=tvOS' -derivedDataPath <dd> -allowProvisioningUpdates build
# iPad
xcodebuild -project NovaCluster.xcodeproj -scheme NovaClusterPad -configuration Release \
  -destination 'generic/platform=iOS' -derivedDataPath <dd> -allowProvisioningUpdates build
xcrun devicectl device install app --device <udid> <dd>/Build/Products/Release-iphoneos/NovaCluster.app
```

Build both targets before you commit, because the sources are shared. Because the NAS mount is
unreliable, build from a local copy of the source with your own `-derivedDataPath`.

## Test

```sh
xcodebuild -project NovaCluster.xcodeproj -scheme NovaClusterMac -configuration Release \
  -destination 'platform=macOS' -derivedDataPath <dd> test
```

There are 138 XCTest cases, all passing in 1.7.0. They are organised in the house's 7 categories in `SecurityTests` … `FrameTests` (`Tests/NodeLinesTests.swift`), which `Tests/Cluster11SevenCatTests.swift` extends for 1.1.0 and `Tests/Games14SevenCatTests.swift` extends for the 1.4.0 Games screen (19 cases: Security 2, Performance 2, Retry 2, Unit 4, Integration 2, Functional 3, Frame 4) and `Tests/Games15ChessSevenCatTests.swift` for the 1.5.0 chess rivalry card (15 cases: Security 2, Performance 2, Retry 2, Unit 2, Integration 2, Functional 2, Frame 3) and `Tests/Folding16SevenCatTests.swift` for 1.6.0 Folding@home (13 cases: Security 2, Performance 1, Retry 2, Unit 2, Integration 2, Functional 1, Frame 3) and `Tests/Folding17SevenCatTests.swift` for the 1.7.0 Folding@home view (15 cases: Security 2, Performance 1, Retry 2, Unit 3, Integration 2, Functional 2, Frame 3), plus feature tests (`Tests/ConstellationTests.swift`, `Tests/KioskTests.swift`, `Tests/NodeFactsTests.swift`, `Tests/GamesTests.swift`, `Tests/PhoneLayoutTests.swift`). The constellation tests pin the shared hash and random stream so the screensaver's sky can't shift silently. The test bundle
is not hosted in the app: it has no window, no live hub, and no real UserDefaults or Keychain. The
sources under test are compiled straight into the bundle. The network is stubbed with a `URLProtocol`.

| Category | Covers |
|---|---|
| Security | hub text becomes one clean bounded line · display names can't spoof lines · the token travels in a header, not the URL |
| Performance | decoding plus building lines stays fast (timed bound) · cleaning huge input stays bounded |
| Retry | failures count up and then recover with both lines · garbage keeps the last good snapshot |
| Unit | display name and alias · purpose fallback · state mapping |
| Integration | all ten nodes carry both lines · the cache goes only to the injected suite |
| Functional | hub job text is shown verbatim · an older hub never gets an invented job · detail has everything |
| Frame | height is fixed whatever the text · a narrow width still shows two lines |
| Folding 1.6 | hub text cleaned in reasons/why/headline · no passkey can be decoded or re-encoded · a 1.5 hub (no `folding`) shows nothing · a malformed `folding` block never breaks `/cluster` · state/symbol/line helpers · why-groups biggest first · identity-pending card still shows node status · the strip fits Mac/TV/iPad/iPhone widths (one line when wide) · the badge has one fixed size |
| Chess 1.5 | review link opens only nova.digitalnoise.net · opponent names only from the hub, cleaned, "Challenger" fallback · a 1.4 hub (no `chess`) shows no card · odd/partial chess blocks decode · W/D/L, score ring, streak, accuracy helpers · recent games read from Little Mister's side · the wide board with the card (full and empty) still fits TV / Mac / iPad without scrolling |
| Games 1.4 | old (1.3) and new payloads decode · hostile text is cleaned, only mac/web become a badge · decode + derive is fast · timeline/week/totals/DEFCON/sparkline helpers · the model polls the new payload · the wide board fits a 1920×1080 TV, its 1740×960 safe area, a 1440×900 Mac window and an 1180×820 iPad without scrolling · iPhone and iPad portrait never overflow sideways |

Screenshots of the Games board: run the tests with `TEST_RUNNER_NOVA_SHOTS_DIR=<dir>` (and optionally
`TEST_RUNNER_NOVA_GAMES_JSON=<a saved /games payload>`); `testGames14Screenshots` writes Mac, TV, iPad
(landscape + portrait), iPhone, empty and old-hub PNGs; `testChess15Screenshots` adds `chess-*` renders with the rivalry card.

## Release

1. Bump `MARKETING_VERSION` / `CURRENT_PROJECT_VERSION` in `project.yml`, then run `xcodegen generate`.
2. `xcodebuild archive` for both schemes, then `-exportArchive` with `method = debugging` (team `QRRCB8HB3W`).
3. Export to `/Volumes/Data/xcode/binaries/YYYYMMDD-NovaCluster-vX.Y.Z/`, which holds `Nova Cluster.app`,
   `iPad/NovaCluster.ipa` + `iPad/NovaCluster.app`, `TV/NovaCluster.app`, and `NovaCluster-vX.Y.Z-buildN.dmg`
   (drag to Applications).
4. Copy the folder to `/Volumes/nas/binaries/` (lowercase; the volume is case-sensitive). Wrap every NAS command
   in `timeout`.
5. Install the Mac app in `/Applications` here and on office-2 (move the old one to `~/.Trash/` first), relaunch it
   if it was running, and `codesign --verify` it.

## Performance

The animated layers draw in SwiftUI `Canvas` + `TimelineView`. The map runs at 30 fps and is rendered
through Metal with `drawingGroup`. The dashboard starfield also runs at 30 fps, the hero at 15 fps, and
the wordmark's breath at 10 fps. The map, starfield and hero pause when the scene is inactive. They have fixed sizes, so
a tick never re-lays out the window. Text and panels change only when a poll lands. Measured on the M3
Ultra at 1440×900 with live traffic, the app uses about 24–28 % of one core.

## Files

| File | Contents |
|---|---|
| `project.yml` | xcodegen spec: the Pad, Mac and Tests targets, Info.plist keys, signing and version |
| `NovaCluster/NovaClusterApp.swift` | app entry: iOS `WindowGroup` (idle timer off), macOS `Window` + `Settings` + View menu (⌘1/⌘2/⌘R) |
| `NovaCluster/Cluster.swift` | `/cluster` model, 2 s poller, offline cache, finished request → `CometQueue`, `TokenTicker`, `-demoBusy` |
| `NovaCluster/ClusterConfig.swift` | hub/node/token storage, Keychain, `novacluster://` deep links, environment setup |
| `NovaCluster/ClusterMap.swift` | station and moon view models, ring geometry, map renderer, station labels |
| `NovaCluster/NodeLines.swift` | per-machine LLM-job + purpose lines (text, cleaning, fixed-height view) |
| `NovaCluster/Views.swift` | root view (view switch), wordmark, header + odometer hero, side panel, footer, iPad settings sheet |
| `NovaCluster/DashboardView.swift` | Minion-style dashboard: machine hues, traffic starfield, machine cards, lesson, totals |
| `NovaCluster/GamesModel.swift` | `/games` payload (1.3 + 1.4 + 1.5 `chess`, all optional), 5 s poller, `GameNames`, `GameStyle`, `EventStyle`, `OutcomeStyle`, `Defcon`, `GamesStats`, `ChessStats` |
| `NovaCluster/GamesView.swift` | the Games screen: `GamesLayout`, `GamesBoard`, tiles, live table cards (timer, DEFCON gauge, approval sparkline), activity + 7-day charts, feed, today, fame, recent, system panel, chess rivalry card (`RivalRow`, `ScoreRing`, `WDLBar`, `ChessGameRow`, `ReviewLine`) |
| `NovaCluster/Folding.swift` | 1.6 Folding@home: lenient `FoldingSummary`/`FoldingNode` payload, `FoldState`, `FoldingText` helpers, `FoldingBadge`, `FoldingCard` strip, `FoldingDetailRows` |
| `NovaCluster/PhoneLayout.swift` | iPhone layout: `DeviceLayout` unit, card columns, strip padding, `phoneScroll` |
| `NovaCluster/Palette.swift` | palette, model-family hues, number and age formatting, dust layer |
| `NovaClusterMac/MacSettings.swift` | macOS Settings window |
| `NovaCluster/Assets.xcassets`, `NovaClusterMac/Assets.xcassets` | iPad and macOS app icons |
| `Tests/NodeLinesTests.swift` | XCTest suite covering all 7 categories |
| `Tests/GamesTests.swift`, `Tests/Games14SevenCatTests.swift`, `Tests/Games15ChessSevenCatTests.swift` | Games payload, helpers, layout and rendered-board frame tests (+ optional screenshots) |

## Version history

| Version | Date | Notes |
|---|---|---|
| 1.7.0 (12) | 2026-12-01 | Folding@home view (fifth, after Games; ⌘5, `novacluster://view?mode=folding`, kiosk): count-up hero (donor or team points, rank, WUs; "Awaiting first credit" before the first credit), one animated ring per node (progress, PPD, ETA, project; pulsing atom / pause-reason glyph / grey offline), cluster PPD, counts and why-paused groups. Siri Remote left now steps back one view. The 1.6 dashboard strip is a little tighter so it stays one line with current system fonts; 138/138 tests pass |
| 1.6.0 (11) | 2026-12-01 | Folding@home on every node: map/card badge with WU progress ring or pause-reason glyph, drill-down section, dashboard strip (team points, rank, WUs today, PPD, folding/paused counts, why paused; "identity pending" until the donor identity exists). Hub `/cluster` `folding` block + `/folding`; 123/123 tests pass |
| 1.5.0 (10) | 2026-11-11 | GTNW Chess on the Games screen: crown/ivory GameStyle, chess feed icons (live ply, takeback, move, draw offer, resign), WIN/LOSS/DRAW chips, and a CHESS RIVALRY card (Little Mister vs each opponent and vs Nova: score ring, W/D/L bar, current + longest streak, average accuracy, last games, Nova's newest review). Opponents are "Challenger" unless they consented (play.consent); hub `/games` 1.5; 110/110 tests pass |
| 1.4.1 (8) | 2026-11-11 | Recent sessions: a session left open for more than 10 min shows a muted LEFT OPEN chip, not LIVE (same rule as live tables); 95/95 tests pass |
| 1.4.0 (7) | 2026-11-11 | Games redesign: header tiles, live table cards (timer, APM, last event, GTNW DEFCON gauge + approval sparkline), 60-min activity chart, animated live feed, today per game, 7-day chart, hall of fame, AI/relay/DB panel; fits a 1080p TV; hub `/games` 1.4; 94/94 tests pass |
| 1.3.0 (6) | 2026-11-10 | Games view: Games DB health, live and recent sessions, Casting Director AI calls, relay counters, game LLM jobs (hub `/games`) |
| 1.2.0 (5) | 2026-11-06 | iPhone: universal iOS target, phone layout for all three views, `iphone` viewer node; 71/71 tests pass |
| 1.0.1 (2) | 2026-10-17 | Every machine shows its LLM job and core purpose in both views; release build is clean; 17/17 tests pass; DMG |
| 1.0.0 (1) | 2026-10-16 | First release: live Mac + iPad view of the whole cluster's LLM traffic |
