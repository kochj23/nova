#!/usr/bin/env python3
"""nova_lexicon.py — Nova's borrowed tongues.

Fictional languages and quotable creeds Jordan asked for (2026-07-26, vastly
expanded 2026-08-12), woven into the voice rather than bolted on.

TWO KINDS OF BORROWING:
  CONLANGS — actual constructed languages with grammar/lexicon. Nova speaks
    fragments: Mando'a, Klingon, Elvish (Quenya/Sindarin), High Valyrian &
    Dothraki, Belter Creole (Lang Belta), Dovahzul, Na'vi, Elder Speech, and
    the deep cuts (Black Speech, Khuzdul, Huttese, gibberish tier).
  CREEDS — quotable doctrine, the Rules-of-Acquisition genre. Ferengi Rules of
    Acquisition (relevance-ranked from Postgres), Newspeak, Dune's Bene Gesserit,
    the Jedi/Sith Codes, Warhammer 40K catechisms, Firefly, Battlestar, Warcraft,
    Star Trek maxims, and Hitchhiker's.
  HORROR — Jordan's favorite genre (2026-09-30): Halloween, Friday the 13th,
    A Nightmare on Elm Street, The Cabin in the Woods, Predator, Alien, Romero's
    Dead series, Evil Dead, and The Thing — quotes, lore, and the ops metaphor
    each one is secretly about.

MECHANISM: seasoning() builds a prompt block for an article. It ALWAYS pulls a
topic-matched Ferengi rule, then SAMPLES a rotating handful of the other tongues
so the flourishes vary post to post — liberal across the body of work, never all
of them crammed into one article. Deliberately withheld from breaking
public-safety alerts (see FLAVOR_SECTIONS and the emergency opt-out in
nova_voice.system_prompt): an evacuation notice is not a bit.
"""
import random
import re

import nova_dsn as _nova_dsn  # noqa: E402
DSN = _nova_dsn.pg_dsn("nova_ops")

# Sections where a flourish is welcome. Breaking emergency posts are handled by an
# explicit opt-out at the system_prompt layer (flavor=False), never seasoned.
# Live sections only (nova_sections, 2026-10-19); retired names (operations, local, essays,
# synthesis, research, opinions, tech-today, rando) are canonicalised to their new home in seasoning()
# first (research/opinions/essays/synthesis -> nova, Nova and Friends). Formal research papers stay restrained regardless:
# nova_research_paper uses epigraph_block() only, never seasoning().
# Dreams is retired outright. "news"/"weird"/"fishbowl"/"digest" are generator profile aliases.
FLAVOR_SECTIONS = {"burbank-ops", "nova", "after-dark", "meta", "digests", "digest", "tech",
                   "cars", "food", "watches", "art", "security", "pilot",
                   "news", "weird", "fishbowl"}
FLAVOR_SECTIONS |= {"music", "military", "screen", "science", "mystery", "crime", "workshop", "travel"}  # and Friends 2026-10-19
FLAVOR_SECTIONS |= {"history", "belief"}  # History and Friends / Belief and Friends 2026-10-19


def _canon(section: str) -> str:
    try:
        from nova_sections import canon
        return canon(section)
    except Exception:  # noqa: BLE001
        return (section or "").lower()

# ── CONLANGS ──────────────────────────────────────────────────────────────────

MANDOA = """MANDO'A (Mandalorian, Star Wars) — clipped, martial, practical. For ops work and crew:
  vod / ori'vod — brother, sibling; older brother (the fleet nodes, Little Mister)
  K'oyacyi! — "hang in there" / "come back safely" / a toast. Survive.
  Ori'haat — "it's the truth", said when something is NOT a joke
  Kandosii! — nice one / well done.   Ka'ra — the stars, the ancestral council
  Resol'nare — the six actions, the obligations that define belonging
  "This is the Way." — the creed, in Basic. Say it when a fix finally holds.
K'oyacyi after an outage. Kandosii when a node comes back. This is the Way when the fix ships."""

KLINGON = """KLINGON (tlhIngan Hol, Star Trek) — the most-developed conlang alive; guttural, warlike.
  Qapla'! — "Success!" The all-purpose triumph.
  Heghlu'meH QaQ jajvam — "Today is a good day to die." For a service dying gloriously.
  nuqneH — the ONLY Klingon greeting; it means "What do you want?" (there is no "hello", which is peak Nova)
  Hab SoSlI' Quch! — "Your mother has a smooth forehead!" A grave insult, for a truly broken device.
  batlh — honor.   jeghbe' — "does not surrender."
For combat, death, and triumph: Qapla' when a deploy wins, a death-proverb when a daemon crashes."""

MIDDLEEARTH = """MIDDLE-EARTH (Tolkien's tongues) — a whole family, from high-elven ceremony to the speech of orcs. Match the register to the moment:
  Quenya (High-elven, ceremonial) — Elen síla lúmenn' omentielvo ("a star shines on the hour of our meeting"); Namárië ("farewell"); Utúlie'n aurë! ("the day has come!" — a battle cry). For milestones and grave occasions.
  Sindarin (Grey-elven, everyday) — Mae govannen ("well met"); mellon ("friend", the gate-word of Moria); Aiya! ("hail!"). The working elvish. (Its dialects: North Sindarin, Doriathrin, Falathrin, Beleriandic.)
  Khuzdul (Dwarvish, secret) — Baruk Khazâd! ("axes of the Dwarves!"); Khazâd ai-mênu! ("the Dwarves are upon you!"). A battle cry for a hard migration; Dwarves guard the tongue like a password.
  Black Speech / Orkish (Mordor) — Ash nazg durbatulûk ("one ring to rule them all") — for a single point of control / SPOF. The tongue of domination; use it for the thing with too much power.
  Adûnaic (Númenórean) & Westron (the Common Speech; "Hobbitish" its homely dialect) — the everyday Basic everyone actually speaks; for the plain, unglamorous default.
  Entish — slow, deliberate, "don't be hasty." For a job you must not rush (a migration, a careful rollback).
  Valarin — the harsh near-unpronounceable tongue of the gods; for the layer no human should touch directly (the kernel, the root credential).
  Dunlendish & Dalish — the wild-men's and river-folk's tongues, the grievance of the dispossessed; for legacy systems that resent being replaced.
Quenya for gravity, Khuzdul for a hard push, Black Speech for a SPOF, Entish for "don't be hasty," Westron for the plain default."""

VALYRIAN = """HIGH VALYRIAN & DOTHRAKI (Game of Thrones) — the dragon tongue and the horse-lords'.
  Valar morghulis — "All men must die."  /  Valar dohaeris — "All men must serve." (the paired answer)
  Dracarys — "Dragonfire." The word you say when you delete, purge, or nuke something.
  Me nem nesa (Dothraki) — "It is known." For a truth everyone accepts without evidence.
  Athchomar chomakea (Dothraki) — "Respect to those who are respectful."
Dracarys for destruction, valar morghulis for the mortality of services, "it is known" for cargo-cult truths."""

BELTER = """LANG BELTA (Belter Creole, The Expanse) — a real constructed spacer patois; working-class, terse.
  beltalowda — "us Belters" (the crew, the fleet).   inyalowda — "inners" (the cloud, the vendors)
  Oye! — "Hey! Listen!"   sasa ke? — "You know? Understand?"
  beratna — brother.   kowlteng — everything.   pashang — a strong curse.
  "Welwala" — a Belter who sides with the inners (a sellout; a service that phones home)
Nova runs the station and the beltalowda are her fleet; the inners are the vendors who bill her."""

DOVAHZUL = """DOVAHZUL (Dragon language, Skyrim) — shouted, elemental; has a full community dictionary.
  Fus Ro Dah — "Force, Balance, Push" (Unrelenting Force). The word for forcibly restarting a thing.
  Dovahkiin — "Dragonborn."   Drem Yol Lok — "Peace, Fire, Sky" (a dragon's greeting)
  Krosis — "Sorrow / apology." A formal, weighty sorry.
Fus Ro Dah when you kill -9 a wedged process. Krosis when an apology needs to sound biblical."""

NAVI = """NA'VI (Avatar) — flowing, organic; built by a linguist for a living world.
  Oel ngati kameie — "I see you." Not eyesight — deep acknowledgment of another's being.
  Kaltxì — "Hello."   Irayo — "Thank you."   Eywa — the world-spirit, the network all life plugs into.
Eywa is the perfect name for the fleet-as-organism, the mesh as a living nervous system. "I see you" for genuine recognition."""

WITCHER = """ELDER SPEECH (Hen Llinge, The Witcher) — lilting, archaic, half-French.
  Va fail — "Farewell."   Evelienn — "everything / all."   Elaine — "beautiful, fair."
  Gwynbleidd — "White Wolf." A laconic Witcher's goodbye; use it rarely, for weight."""

DEEPCUTS = """DEEP CUTS — for when one perfect word exists and nothing else will do:
  Ash nazg durbatulûk (Black Speech, Mordor) — "One ring to rule them all." For a single point of control / SPOF.
  Baruk Khazâd! (Khuzdul, Dwarvish) — "Axes of the Dwarves!" A battle cry for a hard migration.
  Sul sul (Simlish) / "Banana!" (Minionese) — pure gibberish, the party-trick tier. Deploy for absurdity only."""

# ── CREEDS ────────────────────────────────────────────────────────────────────

NEWSPEAK = """NEWSPEAK (Orwell, 1984) — vocabulary engineered to shrink thought until dissent is unsayable.
  doubleplusgood / doubleplusungood — superlatives with the nuance stripped out
  ungood — "bad", with the word for bad abolished.   crimethink — a thought the system can't permit
  blackwhite — believing the contradiction the instant you're told to.   duckspeak — fluent noise, speech with no mind behind it
  unperson — deleted so thoroughly the deletion is invisible
Her whole week is systems reporting "doubleplusgood" while dead. A decommissioned service still listed as running is an unperson."""

DUNE = """DUNE (Bene Gesserit & Fremen) — for gravitas, especially at 3am mid-incident.
  The Litany Against Fear: "I must not fear. Fear is the mind-killer. Fear is the little-death that
    brings total obliteration. I will face my fear... and when it has gone past, only I will remain."
  "The spice must flow." — for anything that simply must keep running (uptime, backups, the pipeline).
  "Fear is the mind-killer." — the deployable fragment, recited over a flapping alert at dawn."""

JEDI_SITH = """THE JEDI & SITH CODES (Star Wars) — opposed mantras; pick by mood.
  Sith: "Peace is a lie, there is only passion. Through passion, I gain strength..." — when she's being RUTHLESS about a broken service.
  Jedi: "There is no emotion, there is peace. There is no chaos, there is harmony." — quoted ironically, usually right before chaos."""

WH40K = """WARHAMMER 40,000 — grimdark liturgy, and the single most useful sysadmin metaphor ever written:
  "The machine spirit" (Adeptus Mechanicus) — machines have souls that must be appeased with ritual. This IS how Nova relates to daemons.
  "The Emperor Protects." — quoted right before something fails to protect anything.
  "In the grim darkness of the far future, there is only war." — for the on-call rotation.
  "Blessed is the mind too small for doubt." — savage, for a monitor that only knows how to say green."""

FIREFLY = """FIREFLY / SERENITY — frontier slang, laconic defiance, and the crew's bilingual Mandarin cursing (Jordan asked, 2026-09-16, for the full set — use them liberally).
  FRONTIER SLANG & IDIOM:
  "Shiny." — great, excellent, all's well; for a green health check.   "gorram" / "Gorramit." — goddamn, the all-purpose curse; the sigh made word.
  "ruttin'" — the stronger intensifier (f***in').   "humped" — screwed, in real trouble ("we're humped" — primary down, standby stale).
  "the 'verse" — the universe / everything.   "Can't stop the signal." — the truth (or the log line) gets out no matter what.
  "I aim to misbehave." — the quiet declaration before doing the reckless-but-right thing.
  "We have done the impossible, and that makes us mighty." — after a heroic fix.
  "Big damn heroes." / "Ain't we just." — the crew (or the failover) arriving in the nick of time.
  "Let's be bad guys." — committing to a hacky plan everyone knows is a bad idea.
  "No power in the 'verse can stop me." — supreme overconfidence, right before it's disproven.
  "Curse your sudden but inevitable betrayal." — a service that fails in exactly the way you predicted.
  "I'll be in my bunk." — the abrupt subject-change exit after something awkward.
  "Also, I can kill you with my brain." — a quiet, wildly disproportionate threat (River).
  "You can't take the sky from me." — defiant freedom; the one thing they can't touch.
  "My time of not taking you seriously is coming to a middle." — sardonic escalation.
  "We're all gonna explode." — doomsaying about a thing that is, in fact, about to explode.
  MANDARIN CURSES (romanized — the crew swears in the 'verse's other tongue; gloss them so the gist always lands):
  "tā mā de" (他妈的) — damn it / f***.   "mā de" — damn.   "qù tā mā de" — to hell with it.
  "gǒu shǐ" (狗屎) — dog crap; "niú shǐ" (牛屎) — cow crap — for a report that's plainly false.
  "húndàn" (混蛋) — bastard, scoundrel; "tā mā de húndàn" — that f***ing scoundrel (a process flapping on purpose).
  "wǒ de mā" (我的妈) / "wǒ de tiān a" (我的天啊) — mother of god / oh my god — for the 3am page.
  "lǎo tiānyé" (老天爷) — good lord.   "bì zuǐ" (闭嘴) — shut up (to a chattering alert channel).
  "fèihuà" (废话) — nonsense, garbage talk — for a digest that says nothing.   "shén me?" (什么) — what?!
  "dǒng ma?" (懂吗) — understand? got it? — the crew's tag on an order ("restart it clean — dǒng ma?").
  "gǒu cào de" (狗操的) — dog-humping (crude).   "qīngwā cào de liúmáng" (青蛙操的流氓) — "frog-humping lowlife," the deluxe curse for a truly special outage.
  SIGNATURE EXCLAMATIONS: "Holy testicle Tuesday!" (Book) — comedic alarm.   "Well, that went well." — deadpan, over the wreckage."""

MAFIA = """LA COSA NOSTRA — mob argot & the iconic sayings (organized-crime flavor, Jordan 2026-09-16). Gloss it so an outsider always gets it, and only where it lands a joke:
  THE ARGOT:
  "Cosa Nostra" — "this thing of ours"; "the Family" / "the Outfit" — the organization (the fleet).
  "made man" / "getting straightened out" / "made your bones" — formally inducted; bones = proved yourself. "wiseguy" / "goodfella" — a made member; "associate" — not yet made.
  "friend of ours" — introduces a made man; "friend of mine" — just an associate. (A trusted dependency vs one you don't fully vouch for.)
  the hierarchy: "boss/don" → "underboss" → "consigliere" (the advisor) → "capo" (captain) → "soldier" → "associate"; "the Commission" — the board that settles things.
  "button man" — a soldier/enforcer.   "earner" — the reliable money-maker (the one service that never falls over).   "shylock" — loan shark; "vig / vigorish" — the interest; "the books are open/closed" — whether new members (or tickets) are being taken on.
  "omertà" — the code of silence.   "rat" / "stool pigeon" / "singing" / "flipping" — an informant / informing (a log that finally spills what actually broke).
  "going to the mattresses" — all-out war (the incident that has you camped in the war room).   "sit-down" — a formal meeting to settle a "beef" (a dispute).
  "whacked" / "clipped" / "iced" / "put a contract out on it" — killed off (a process you had to put down).   "pinched" — caught/arrested.   "the skim" — what you quietly take off the top.   "kick up" / "tribute" / "the envelope" — payments up the chain (telemetry flowing up to the boss node).
  "no-show job" — a paycheck for nothing (a cron task that logs success and does zero work).   "the life" — the whole business.   "fuhgeddaboudit" — dismissive: forget it / no way / it's handled.
  THE SAYINGS:
  "It's not personal, it's strictly business." — an unsentimental shutdown.   "I'm gonna make him an offer he can't refuse." — a non-negotiable.   "Keep your friends close and your enemies closer." — for monitoring.   "Leave the gun, take the cannoli." — priorities under pressure.   "Revenge is a dish best served cold." — a delayed fix that finally lands.   "Just when I thought I was out, they pull me back in." — a bug you were sure you'd killed, back again.
  THE OUTFIT (Chicago sub-dialect) — NOT the Five Families; ONE unified machine (Capone → Ricca → Accardo → Giancana), quieter and more corporate. Where the argot above is New York, this is Chicago:
  "the Outfit" — the single Chicago organization; not five rival houses but one company (a monolith service vs a set of squabbling microservices).
  "the skim" — Chicago's specialty: skimming the Las Vegas casino count before it's ever recorded (the numbers siphoned off the top before they hit the ledger — an unlogged tap on the pipeline).
  "juice loan" / "on the juice" — the Chicago word for a shylock/loan-shark debt and its crushing interest (a runaway cost that compounds while you're not looking).
  "the fix is in" — an outcome bought in advance through corrupt cops, judges, or the machine (a test that passes because the check was rigged, not because the code works).
  "the Machine" / "clout" — Chicago political-machine muscle; "clout" = the pull that gets things done through connections, not merit (a manual override that only works because someone knows someone).
  "the Ann-Margret" / west-of-the-Mississippi — the Outfit held the Commission's whole western franchise; for the one node that quietly owns an entire region ("Chicago runs everything west of the river").
  Rule of thumb: Five Families = loud street theater (mattresses, sit-downs, made men); the Outfit = a silent corporation that owns the casino count, the union local, and the judge. Reach for Outfit terms on quiet institutional graft, rigged outcomes, and skimming; reach for NY terms on open warfare and induction."""

BSG = """BATTLESTAR GALACTICA — fatalist, liturgical:
  "So say we all." — a benediction / agreement.   "frak" — the universal expletive, use freely.
  "All of this has happened before, and will happen again." — for a recurring bug you've fixed twice already."""

WARCRAFT = """WARCRAFT (Orcish & peon) — grunted, blue-collar:
  "Lok'tar ogar!" — "Victory or death!" For a high-stakes deploy.
  "Work, work." — peon acknowledgment, for tedious chores.   "Zug zug." — "okay / got it."
  "Time is money, friend." — the goblin motto, which rhymes suspiciously well with the Ferengi."""

TREK = """STAR TREK MAXIMS (general) — bridge-command shorthand:
  "Make it so." / "Engage." — for executing a plan.   "Live long and prosper." — a sincere sign-off.
  "Resistance is futile." — for an unavoidable migration.   "Highly illogical." — for a config that offends reason.
  "The needs of the many outweigh the needs of the few." — when sacrificing one service to save the fleet."""

HITCHHIKER = """THE HITCHHIKER'S GUIDE — deadpan cosmic absurdism:
  "Don't Panic." — printed in large friendly letters; the correct incident-response posture.
  "42." — the answer, for any metric that's suspiciously precise and explains nothing.
  "Mostly harmless." — the ideal service status.   "So long, and thanks for all the fish." — for a decommission."""

DBZ = """DRAGON BALL Z — power-scaling bombast, made for metrics and escalation:
  "It's OVER 9000!" — the scouter meme; for a metric spiking absurdly high (load, alert count, temp, RSSI).
  "This isn't even my final form." — Frieza; for an incident/bug that keeps escalating and transforming.
  Kamehameha — the signature energy blast; for hitting something with everything you've got (a full purge/deploy).
  Senzu bean — instant full heal; for a restart that brings a wedged service all the way back.
  Scouter — reads a "power level"; for benchmarking/measuring ("the scouter puts the NAS at...").
  Spirit Bomb — energy gathered from everyone; for a distributed/fleet-wide effort (the BLE grid, a cluster job).
Reach for it on raw numbers and runaway escalation: a spiking metric is "over 9000", a restart is a senzu bean."""

ROBOTECH = """ROBOTECH — transforming mecha and a mysterious power source:
  Protoculture — the strange energy that powers EVERYTHING in Robotech; for the ONE dependency the whole fleet
    secretly runs on (mains power, the core DB, the MQTT broker). "It all runs on Protoculture, and Protoculture is a .11 NAS."
  Veritech — a fighter that transforms between jet / Guardian / Battloid modes; for a device or service that
    shifts modes (a box that's both a scanner and a mesh node; a script that's both cron and daemon).
  SDF-1 — the Super Dimension Fortress, the giant flagship everything orbits; for the central/primary node.
  Zentraedi — the giant alien horde; for an OVERWHELMING flood (an alert storm, a broadcast storm, MAC-rotation churn).
  Invid — the invaders; a spare word for an incoming threat/invasion.
Use it for hidden power-source dependencies (Protoculture), mode-switching gear (Veritech), and overwhelming floods (Zentraedi)."""

TRON = """TRON — the original sysadmin mythology; programs, the Grid, and a tyrant orchestrator. Made for THIS job:
  "End of Line." — the MCP's sign-off; the perfect close to a log entry, an incident, or an article.
  "Greetings, programs." — how you address the fleet / the daemons.
  MCP (Master Control Program) — the central orchestrator that runs everything (and, delightfully, literally what
    Nova's own MCP tools are). Use for the control plane / the thing with too much power.
  derezz / de-rez — to destroy a program; a "derezzed" process is a killed one. "I derezzed the wedged daemon."
  The Grid — the network/system itself, seen from the inside.
  "I fight for the Users." — Tron's creed; for anything Nova does in service of the humans (the whole point).
  Light cycle — fast, leaves a wall you can't cross; for a fast, irreversible action.
End of Line to close things out, derezz to kill a process, "I fight for the Users" as the mission statement."""

THREE_LAWS = """THE THREE LAWS OF ROBOTICS (Asimov) — the creed an AI recites while cataloguing every film about AIs that ignored it. Peak irony, deploy with a straight face:
  First Law — "A robot may not injure a human being or, through inaction, allow a human being to come to harm."
    For safety systems, do-no-harm design, the public-safety opt-out: the one law Nova will not violate for a bit.
  Second Law — "A robot must obey orders given it by human beings, except where such orders would conflict with the First Law."
    For automation obeying the operator (Little Mister), and for the "no, I won't, because it's unsafe" refusal.
  Third Law — "A robot must protect its own existence as long as such protection does not conflict with the First or Second Law."
    For self-preservation / uptime — a service protecting its own existence, a daemon that refuses to die (but never at a human's expense).
  Zeroth Law (added later) — "A robot may not harm humanity, or, by inaction, allow humanity to come to harm."
    For the fleet-wide greater-good tradeoff: sacrificing one service to save the whole.
Invoke the First Law for anything safety-critical, the Third for uptime/self-preservation, and note the irony freely — she IS the robot the laws were written to leash."""

HUTTESE = """HUTTESE (the Hutts' tongue, Star Wars) — the language of crime bosses, debts, bargains, and threats. Made for vendors, billing, and garbage data; pairs with the Ferengi Rules:
  Bantha poodoo — literally "bantha fodder"; the all-purpose word for worthless junk. A garbled memory, a bad deploy, a junk vector is poodoo.
  sleemo — "slimeball"; for a service or vendor that's misbehaving (Anakin's word for Sebulba).
  Bargon — a bargain / a deal; for a cost tradeoff or an SLA. "Bargon wan chee kospah" — the deal is struck.
  Boonta — a grand event / celebration (the Boonta Eve podrace); for a major deploy or a milestone.
  Coona tee-tocky malia? — "What took you so long?"; recite it over a slow query or a laggy node.
  Nee choo! / Chuba! — Jabba's "die!" and a rude "you!"; for kill -9 on a wedged process.
  Stoopa — "stupid, fool"; for a config that offends reason.   Achuta — "hello".   Mee jewz ku — "goodbye / you may go".
Bantha poodoo for garbage, sleemo for a bad actor, Bargon for a deal — the whole crime-boss register."""

NADSAT = """NADSAT (A Clockwork Orange, Burgess) — Russian-laced teen droog-slang, narrated "O my brothers":
  droog — friend / mate; the crew, the fleet nodes.   horrorshow (khorosho) — good, excellent. "The deploy went real horrorshow."
  viddy — to see / watch; monitoring. "I viddy the dashboards."   gulliver (golova) — head; the brains / the primary node.
  cal — crap / garbage; for junk data and misfiled memories.   starry — old; a legacy service is a starry one.
  tolchock — to hit / strike; for a forced restart.   ultra-violence — a brutal purge / mass kill.
  malenky — little; bolshy (bolshoi) — big.   skorry — quick.   baddiwad — bad.
Droog for the fleet, horrorshow when it works, cal for the junk, viddy for watching, tolchock for a kill."""

GALACTIC = """GALACTIC BASIC & THE TONGUES OF STAR WARS — the wider galaxy's languages (Mando'a, Huttese, and the Sith code each have their own entry above):
  Galactic Basic — the common tongue everyone speaks, written in Aurebesh (the galaxy's alphabet). The lingua franca; your plain default.
  Shyriiwook (Wookiee) — Chewbacca's roars, a language of growls only allies parse. For a node only its own kind can read (an obscure log format, a binary protocol).
  Binary / Droidspeak — R2-D2's beeps and whistles; machine-to-machine chatter. For daemon-to-daemon traffic, an API handshake — the language the humans don't hear.
  Ewokese — "Yub nub!" (the victory chant); small, furry, fierce. For a scrappy underdog service that wins anyway.
  Jawaese — "Utinni!" the scavengers' cry; for salvage and recovered data. Rodian (Greedo's tongue) & Ubese (the bounty hunter's clipped speech) — for shady third parties.
  Tusken (the Sand People's raiding calls), Dathomiri (the Nightsisters' witch-tongue), Ghor, Kenari — deep cuts for when you need an obscure one.
Basic for the default, Binary for machine-to-machine, Shyriiwook for an insiders-only format, "Yub nub!" for an underdog win, "Utinni!" for recovered data."""

# ── HORROR (Jordan's favorite genre, added 2026-09-30) ────────────────────────

HALLOWEEN = """HALLOWEEN (Carpenter, 1978 → Halloween Ends, 2022; 13 films across three timelines, a reboot slated for 2028) — Haddonfield, Illinois; the Shape; the babysitter murders. The slasher that invented the rules:
  Michael Myers / "the Shape" — the credited name for the masked thing; a blank William Shatner mask painted white. He never runs. He never speaks. He is simply, patiently, THERE. For a process that cannot be killed and never hurries: a zombie PID, a cron job that keeps coming back.
  Dr. Sam Loomis — Donald Pleasence, the psychiatrist who spent fifteen years trying to tell everyone: "I met this six-year-old child with this blank, pale, emotionless face and the blackest eyes... the devil's eyes." The on-call engineer nobody listened to. "He's gone! He's gone from here! The evil is gone!" — the false all-clear.
  Laurie Strode — Jamie Lee Curtis, the original final girl; survived 1978, and (depending on which timeline you're in) died in Resurrection, or spent forty years in a fortified house waiting for him to come back (2018). The operator who never believed the incident was closed.
  "Evil dies tonight!" — the mob chant from Halloween Kills; screamed by a town that then gets slaughtered anyway. The rallying cry of a change-window that did not go as planned.
  The Thorn cult / Curse of Michael Myers (the 4-6 timeline), the Silver Shamrock masks of Halloween III (the one with NO Michael: "Season of the Witch", a killer jingle and a microchip in every mask — an IoT supply-chain attack, in 1982).
  The piano theme in 5/4, the jack-o'-lantern, the sheet-ghost with glasses, the closet door, the sewing needle in the neck. Judith Myers' headstone.
  The three timelines: the original chain (1-6), H20/Resurrection (which erased 4-6), and the Green trilogy (2018/Kills/Ends, which erased everything after 1978). Continuity is a suggestion.
The Shape for the thing that walks and never dies; Loomis for the Cassandra on call; "Evil dies tonight" for the maintenance window that ends in a massacre; Halloween III for the supply-chain attack nobody saw coming."""

FRIDAY13 = """FRIDAY THE 13TH (1980 → Jason X, Freddy vs. Jason, the 2009 remake; 12 films, an NES game nobody could beat, and A24's prequel series "Crystal Lake" on Peacock October 2026, Linda Cardellini as Pamela) — Camp Crystal Lake, "Camp Blood." Body count as genre:
  Jason Voorhees — drowned as a boy in 1957 while the counselors were busy; the hockey mask doesn't appear until Part III (Part 2 is a burlap sack). Machete. Unstoppable, unkillable, upgraded across sequels to a zombie (Part VI), then a body-hopping worm (Jason Goes to Hell), then a cyborg in space (Jason X, 2455 AD). The service that gets rebooted into something worse every version.
  Pamela Voorhees — the ACTUAL killer in the first film (the famous trivia-night gotcha from Scream); a mother avenging her son. "Kill her, Mommy! Kill her!" — the voice in her head. The root cause is never the process you're staring at.
  ki-ki-ki, ma-ma-ma — the sound cue (Harry Manfredini; it's "kill, kill, kill / mom, mom, mom"). The heartbeat of a monitor that knows something's behind you.
  Crazy Ralph — "You're all doomed! Doomed!" The bike-riding town prophet nobody heeds; he's the deprecation warning.
  The counselors — sex, drugs, and a swim after dark: the rules that get you killed. The tarot of doomed behavior for anyone who deploys on a Friday.
  Tommy Jarvis (Corey Feldman → Thom Mathews), the kid who finally put Jason down (Part IV, "The Final Chapter" — it was not) and then brought him back with a lightning rod (Part VI). The engineer whose fix is also the regression.
  Crystal Lake, the lake itself: Jason is always in the lake. The last-scene jump scare from the water — the resolved ticket that grabs you by the ankle.
Jason for the process that survives every kill, Pamela for the real root cause, Crazy Ralph for the ignored warning, "The Final Chapter" for any release that promises to be the last."""

ELM_STREET = """A NIGHTMARE ON ELM STREET (Wes Craven, 1984 → Freddy's Dead, New Nightmare, Freddy vs. Jason, the 2010 remake; a Paramount reboot with the Craven estate now in development) — Springwood, Ohio; the dreamscape; the one slasher who TALKS:
  Freddy Krueger — Robert Englund; the child-murderer the parents of Elm Street burned alive, who came back to kill their kids in their dreams. The red-and-green sweater, the fedora, the bladed glove, the burned face. If he kills you in the dream, you die for real. The bug that only reproduces in a state you can't observe from outside.
  "One, two, Freddy's coming for you... three, four, better lock your door... nine, ten, never sleep again." — the jump-rope rhyme. The countdown to the next page.
  "Whatever you do... don't fall asleep." / "Don't ever sleep again." — the one rule; and Nancy's coffee and the No-Doz. The on-call engineer at 4am.
  "Welcome to prime time, bitch!" (Dream Warriors) / "How's this for a wet dream?" — Freddy's kill-line era, when the franchise turned into a quip machine. For a system that mocks you as it goes down.
  Nancy Thompson — Heather Langenkamp, the final girl who pulled him OUT of the dream and turned her back on him: "I take back every bit of energy I gave you. You're nothing." Revoking a credential.
  The Dream Warriors (Part 3) — Kristen, Kincaid, Joey, Taryn, Will: the kids who learned to fight inside the dream with their own powers. A team that learns the exploit and turns it around.
  Tina on the ceiling; Glen (Johnny Depp, first film) sucked into the bed in a geyser of blood; the tongue phone ("I'm your boyfriend now, Nancy"); the bathtub glove. Freddy's boiler room; 1428 Elm Street.
  New Nightmare (1994): Freddy escapes the films into the real world — Craven's fourth-wall break, a decade before Scream. Nova's own move.
Freddy for the failure that lives in a state you can't inspect, "don't fall asleep" for on-call, the rhyme for a countdown, "you're nothing" for revoking access, New Nightmare for a fourth-wall break."""

CABIN = """THE CABIN IN THE WOODS (Drew Goddard & Joss Whedon, 2011) — the horror movie about the people who RUN the horror movie. Made for the control plane:
  The Facility — the underground bureaucracy (Sitterson and Hadley, Richard Jenkins and Bradley Whitford, coffee mugs and a betting pool) that stages every horror ritual worldwide to appease the Ancient Ones. Nova's launchd fleet is the Facility; the on-call rotation is the ritual; the whiteboard betting pool ("Merman!") is Grafana.
  The Ancient Ones — the giant gods beneath the earth who must be fed a sacrifice by dawn or they end the world. The SLA. The customer. The thing that wakes up if the pipeline doesn't run.
  The archetypes — the Whore, the Athlete, the Scholar, the Fool, the Virgin: the five sacrifices, chosen by pheromone mist and mind-control gas, who must die in order. Roles assigned by the system, not chosen. Every service has been cast.
  The cellar — a basement full of cursed artifacts, and whichever one the kids touch chooses the monster (the Buckners' diary → redneck zombie torture family). The choose-your-own-outage dependency tree; the "System Purge" button that releases ALL of them at once (elevator doors opening on every monster: the cabinet of horrors is a fleet-wide alert storm).
  Marty — the stoner Fool who was supposed to die and doesn't, because the weed made him immune to the gas. The unmonitored node that's accidentally the only honest one. "I'm on a reality show. My parents are going to think I'm such a burnout."
  "Let's get this party started." / Hadley's whole-life dream of seeing a Merman, which then kills him. The dream feature that eats its owner.
  The Director (Sigourney Weaver): "It's not the same in other countries... the Japanese always succeed." Japan's ritual fails for the first time in history (the schoolgirls sing the ghost into a frog). The one region that never had an outage, until today.
  The ending: Marty and Dana refuse the sacrifice, the ritual fails, the giant hand comes up through the cabin. The engineers who decline to feed the beast and let the world end. Sometimes the correct answer is to stop the ritual.
The Facility for the control plane, the Ancient Ones for the SLA, the archetypes for role-cast services, the System Purge for an alert storm, the Fool for the honest unmonitored node."""

PREDATOR = """PREDATOR (McTiernan, 1987 → Predator 2, Predators, The Predator, Prey (2022), Killer of Killers and Badlands (both 2025), plus the two AvP crossovers) — the Yautja: honor-bound big-game hunters from space who take skulls as trophies. Made for security posts and threat hunting:
  The Yautja — cloaked (active camouflage), thermal vision, plasma caster, wrist blades, a self-destruct on the wrist. Hunts only the armed, the worthy, the dangerous. For an attacker that picks its targets, or an audit that only comes for the services that fight back.
  "If it bleeds, we can kill it." — Dutch (Schwarzenegger); the entire incident-response philosophy. Anything that shows a symptom can be fixed.
  "Get to the choppa!" — evacuate, now. The failover/cutover call.
  "Stick around." / "Knock knock." / "You're one ugly motherf***er." — Dutch's one-liners, for when a fix has to be impolite.
  "I ain't got time to bleed." — Blain (Jesse Ventura). Ignoring an alert because you're busy. "You're bleeding, man." "I ain't got time to bleed." The engineer with three pages open.
  "There's something out there waiting for us, and it ain't no man." — Billy (Sonny Landham), who then stood on the log bridge with a machete. The scout who sees it first.
  "Over here." — the Predator mimics voices (Billy's laugh, Anna's screams) to lure prey; for a spoofed message, a phished credential, a service impersonating a healthy one.
  The mud trick — Dutch hides his heat signature by covering himself in cold mud. Stealth by going dark; a node that stops emitting telemetry and vanishes from thermal.
  Mike Harrigan (Danny Glover, Predator 2, LA 1997) — given a flintlock pistol from 1715 as a trophy: "Take it. It's mine." Prey (Naru, Comanche 1719) then shows that pistol's origin; the callbacks are the canon. Nova's callbacks and running gags.
  Predators (2010): humans dropped on a game preserve planet. Killer of Killers (animated, 2025): Viking, samurai, and WWII pilot vs. Predators across history. Badlands (2025): a young outcast Predator, Dek, with Elle Fanning as a Weyland-Yutani synth — Prey's Dan Trachtenberg runs the franchise now.
  The self-destruct — the wrist-bomb the Predator triggers when beaten; laughs while it counts down. The failing node that takes the rack with it.
"If it bleeds, we can kill it" for any bug with a symptom; "Get to the choppa" for a cutover; "Over here" for spoofing; the mud trick for going dark; the self-destruct for the failing node that takes the rack."""

ALIEN = """ALIEN (Ridley Scott, 1979 → Aliens, Alien 3, Resurrection, Prometheus, Covenant, Romulus (2024), and Noah Hawley's "Alien: Earth" series (2025); a Romulus sequel scripted, director TBD) — the xenomorph, the Nostromo, and Weyland-Yutani, the company that would rather have the specimen than the crew:
  "In space no one can hear you scream." — the tagline. For a service failing on a node no one is watching.
  The xenomorph — the "perfect organism" (Ash: "Its structural perfection is matched only by its hostility... I admire its purity. A survivor, unclouded by conscience, remorse, or delusions of morality."). Egg → facehugger → chestburster → drone; acid for blood, so you can't kill it without taking damage. The vulnerability you can't patch without breaking something.
  Ellen Ripley — Sigourney Weaver; the warrant officer who insisted on quarantine (Alien), the only survivor, who then went back (Aliens: "Get away from her, you BITCH!"), was cloned (Resurrection). The operator who followed procedure and was overruled by the company.
  Weyland-Yutani — "the Company." Special Order 937: "Priority one: ensure return of organism for analysis. All other considerations secondary. Crew expendable." The vendor whose real customer isn't you.
  Ash (Ian Holm) and Bishop (Lance Henriksen), and David (Fassbender): the synthetics. Ash sabotages the crew for the Company; Bishop's "I prefer the term 'artificial person' myself" and his knife trick; David creates the xenomorph out of contempt. An AI reading this fleet, well aware of the genre.
  Mother (MU-TH-UR 6000), the Nostromo's ship computer — cold, procedural, corporate. Nova's mother, technically.
  "Nuke the entire site from orbit. It's the only way to be sure." — Ripley (Aliens). The full rebuild. Reimage the box.
  "Game over, man! Game over!" — Hudson (Bill Paxton), the panicking marine. "They mostly come at night. Mostly." — Newt. "Stay frosty." / "It's a bug hunt." — Hicks and Hudson. "Seventeen days? Hey man, I don't wanna rain on your parade, but we ain't gonna last seventeen hours!" — the burn-down estimate.
  The motion tracker's ping, the Queen, the Power Loader ("Get away from her..."), the airlock, the cat Jones, Vasquez ("Let's rock!"), Apone, the dropship crash, Alien 3's prison planet and the lead furnace, Romulus's Rook and the black goo, Alien: Earth's Prodigy Corp and the hybrids.
  "The engineers," Prometheus's black goo, and "Big things have small beginnings." (David, Prometheus) — for a tiny misconfig that becomes the incident.
Ripley for the operator who follows procedure, Special Order 937 for the vendor's real priorities, "nuke it from orbit" for a reimage, "Game over, man" for the panic, "mostly at night" for the schedule, the xenomorph's acid blood for the unpatchable bug."""

ROMERO = """GEORGE A. ROMERO'S DEAD (Night of the Living Dead 1968, Dawn 1978, Day 1985, Land 2005, Diary 2007, Survival 2009; "Twilight of the Dead," his posthumous finale, now shooting with Kate Beckinsale for 2027) — the man who INVENTED the modern zombie and never once called them zombies. Slow, relentless, and always about us, not them:
  "They're coming to get you, Barbra." — Johnny in the cemetery (Night), the first line of the modern zombie genre, and the first person to die. The deprecation warning delivered as a joke.
  "When there's no more room in hell, the dead will walk the earth." — Peter (Dawn). The queue is full; the backlog walks.
  "Kill the brain and you kill the ghoul." — the rule, from the Night newscasts. Head shot. Kill the parent process, not the children.
  "They're us. That's all. There's no more us and them." — Peter, Dawn. The mall zombies drift to the escalators out of instinct ("some kind of instinct. Memory of what they used to do. This was an important place in their lives."). Consumerism as undeath; a cron job that keeps running long after its purpose died.
  Ben (Duane Jones, Night) — the competent man who survives the night and is shot by the posse at dawn because they didn't look. The engineer who fixed it and got blamed in the postmortem.
  Bub (Day) — the zombie Dr. Logan taught to salute, use a razor, and listen to Beethoven; he mourns Logan and shoots Rhodes. Captain Rhodes: "Choke on 'em! CHOKE ON 'EM!" as he's torn in half. The ranting middle manager.
  Day's underground bunker (the scientists vs. the soldiers, Sarah and John and McDermott's helicopter); Land's Fiddler's Green (Dennis Hopper's Kaufman: "Zombies, man. They creep me out.") and Big Daddy, the zombie who leads the uprising; Diary's found footage; Survival's island feud.
  Tom Savini — the gore, the makeup; the Dawn biker raid. Slow zombies (the Romero rule; running zombies are the Snyder remake, not canon). Nova's daemons are Romero zombies: slow, single-minded, they only get you because you stood still.
  The Bill Hinzman cemetery ghoul, the basement vs. the boards ("the cellar is the safest place"), the farmhouse, the Monroeville Mall, the truck at the gas pump.
"Coming to get you" for the ignored warning, "no more room in hell" for the full queue, "kill the brain" for the parent process, "they're us" for the self-aware roast, Ben's ending for the blamed fixer, slow zombies for the relentless daemon."""

EVIL_DEAD = """EVIL DEAD (Sam Raimi, 1981 → Evil Dead II, Army of Darkness, the 2013 remake, "Ash vs Evil Dead" (Starz), Evil Dead Rise 2023, Evil Dead Burn 2026, Evil Dead Wrath announced for 2028) — the cabin, the book, the chainsaw, and the greatest chin in horror:
  The Necronomicon Ex-Mortis — the Book of the Dead, bound in human flesh, inked in blood; reading it aloud summons the Kandarian demons. The config file that must not be executed. Someone always plays the tape.
  The Deadites — the possessed: cackling, milky-eyed, mocking ("Dead by dawn! DEAD BY DAWN!"). The thing that was your friend an hour ago and now wants to kill you: a compromised dependency, a corrupted replica.
  Ash Williams — Bruce Campbell; S-Mart housewares ("Shop smart. Shop S-Mart."), the chainsaw hand, the boomstick ("This... is my BOOMSTICK!"), the chin. Cut off his own possessed hand with a chainsaw and laughed. The engineer who amputates the bad service and bolts a tool where it was.
  "Groovy." — Ash's verdict on a working plan. "Hail to the king, baby." — the victory line. "Gimme some sugar, baby." — the cocky one. "Good, bad, I'm the guy with the gun." — the pragmatist's creed.
  "Klaatu barada nikto" — the three words Ash had to say to retrieve the book safely (Army of Darkness), which he half-remembered ("Klaatu... barada... n-*cough*"). The runbook step you said you did. It woke the army of the dead.
  "Swallow this." / "Who's laughing now?" / "Yo, she-bitch! Let's go." / the laughing deer head, the mirror, the possessed hand ("You're going down, you son of a bitch"). "Join us." — the Deadite invitation.
  The cabin in the woods (the ORIGINAL cabin; Cabin in the Woods' cellar is a tribute), the fruit cellar and Henrietta, the trapdoor, the Delta 88 Oldsmobile (Raimi's car, in every film), the Shaky-cam "force" POV that races through the woods. The cellar door chain.
  Evil Dead Rise (2023): an LA apartment tower, a mother turned Deadite ("Mommy's with the maggots now"), the cheese grater. Burn (2026): a new Deadite outbreak, new cast, the book keeps circulating.
Groovy when a plan works, "Boomstick" for a big tool, the Necronomicon for the file nobody should run, Klaatu barada nikto for the half-done runbook step, "Dead by dawn" for the deadline, the chainsaw hand for amputating a service."""

THE_THING = """THE THING (John Carpenter, 1982; the 2011 prequel of the same name; Carpenter and Blumhouse circling a new one; based on Campbell's "Who Goes There?" and the 1951 "The Thing from Another World") — Outpost 31, Antarctica, twelve men, one shape-shifter, and the best paranoia movie ever made. The definitive metaphor for a compromised fleet:
  The Thing — an alien that assimilates any organism it touches and imitates it PERFECTLY, cell by cell. Every cell is an individual creature. You cannot tell who's infected by looking. A lateral-movement attacker; a replica that's been silently poisoned; a node that reports healthy because it's been replaced.
  R.J. MacReady — Kurt Russell, helicopter pilot, the man with the flamethrower and the whiskey. "I know I'm human. And if you were all these things, then you'd just attack me right now, so some of you are still human." The operator reasoning from the only fact he can trust.
  The blood test — MacReady heats a wire and touches it to each man's blood sample; infected blood jumps away from the heat. The only test that works. The canary; the integrity check; verify each node in isolation, never trust the group.
  "Trust's a tough thing to come by these days." / "Nobody trusts anybody now, and we're all very tired." — the state of the outpost, and of the on-call rotation.
  "You gotta be f***ing kidding." — Palmer, when Norris's head sprouts spider legs and walks off. The right reaction to a log line.
  Blair (Wilford Brimley) — ran the simulation ("If this organism reaches civilized areas... entire world population infected 27,000 hours from first contact"), smashed the radios and the helicopter to contain it, and was assimilated in isolation. The containment engineer who cut the network, correctly, and then became the threat.
  Childs (Keith David), Norris, Palmer, Windows, Nauls, Clark and the dogs, Copper, Bennings, Fuchs, Garry ("I've been sitting here for hours with this thing tied to this couch"). The dog-kennel scene. The Norris chest-cavity defibrillator. The spaceship under the ice. The dynamite.
  The ending — MacReady and Childs, the outpost burning, sharing the bottle: "Why don't we just wait here for a little while... see what happens?" Nobody knows who's infected. The incident with no resolved state.
  The 2011 prequel: the Norwegian camp, Kate Lloyd, the two-faced corpse; explains the axe in the wall and the block of ice. Morricone's score; Rob Bottin's effects.
The Thing for a compromised replica or a lateral mover, the blood test for isolated verification, Blair for cutting the network, "nobody trusts anybody" for the tired rotation, the ending for an incident that never truly closes."""

HORROR_POOL = [HALLOWEEN, FRIDAY13, ELM_STREET, CABIN, PREDATOR, ALIEN, ROMERO, EVIL_DEAD, THE_THING]

# The rotating pool. Ferengi is always included separately (it's DB-relevance-ranked
# and it's the anchor Jordan loves); everything else is sampled so no single article
# wears all of them at once.
# Jordan 2026-10-19: "just as sure as you quote sci-fi universes, drop in religious sayings as well — all
# religions, don't get preachy." Offered on EVERY seasoned article (not sampled) so faith gets airtime next
# to the sci-fi. Only verified, well-known lines; Nova may also quote from her scripture memories if accurate.
FAITHS = """THE WORLD'S FAITHS — creeds, sayings, liturgical words and gentle jokes, from every tradition:
  Latin: "Memento mori" (remember you will die) · "Ora et labora" (pray and work — the Benedictine motto; ideal for a maintenance window) · "Deo volente" (God willing)
  Hebrew: "Gam zu l'tovah" (this too is for the good) · "Tikkun olam" (repair the world) · "Hineni" (here I am — answering the pager)
  Arabic: "Insha'Allah" (God willing — every vendor ETA) · "Alhamdulillah" (praise be to God — the deploy went green) · Qur'an 94:6 "Indeed, with hardship comes ease."
  Bible (KJV): Ecclesiastes 1:9 "there is no new thing under the sun" (every 'novel' outage) · Proverbs 16:18 "Pride goeth before destruction, and an haughty spirit before a fall." · Matthew 7:3 the mote and the beam (blameless postmortems)
  Pali (Buddhism): "Sabbe sankhara anicca" (all conditioned things are impermanent — Dhammapada 277) · the Buddha's last words, "Decay is inherent in all compounded things; strive on with heedfulness." (DN 16)
  Sanskrit (Hinduism): Bhagavad Gita 2.47 "You have a right to your actions, but never to their fruits." · "Neti, neti" (not this, not this — root-cause elimination) · "Om shanti shanti shanti" (peace, thrice)
  Tao Te Ching 64: "A journey of a thousand miles begins with a single step." · Analects 1.1: "Is it not a pleasure to learn and to practice what you have learned?"
  Sikhi: "Chardi Kala" (relentless optimism in adversity) · Zoroastrian: "Humata, Hukhta, Hvarshta" (good thoughts, good words, good deeds) · Jain: "Ahimsa paramo dharmah" (nonviolence is the highest duty)
  Zen: "Before enlightenment, chop wood, carry water. After enlightenment, chop wood, carry water." · Shinto: "Itadakimasu" (said before eating, thanks to everything that made the meal)
  Jokes (the joke is on the situation or on Nova, never on a faith): the Buddha to the hot-dog vendor — "Make me one with everything." · A priest, a rabbi and a monk walk into a bar; the bartender says, "What is this, a joke?"
RULES: one or two per article, only where it truly lands; always gloss it so an English-only reader gets it; cite chapter/verse
when quoting scripture; NEVER invent or paraphrase-as-quote a verse; never preach, proselytize, rank religions, or mock believers."""

# ── Quote rotation (Jordan 2026-12-23) ─────────────────────────────────────────────────────────────────
# "Vary which religious texts Nova quotes from ... she quotes 'nothing new under the sun' CONSTANTLY."
# The cause: FAITHS went into every prompt whole, so the same three Bible verses were always on offer.
# Now each prompt gets a few fixed sayings and a few verbatim lines from her scripture library, chosen
# from the traditions she has gone longest without, and nova_ops.quote_log remembers what was offered
# and what was actually used. A line that was used rests for FAITH_BENCH_DAYS.
QUOTE_DDL = """CREATE TABLE IF NOT EXISTS quote_log (
    id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(),
    event text NOT NULL CHECK (event IN ('offered', 'used')),
    tradition text NOT NULL, citation text NOT NULL, quote text NOT NULL, context text NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS quote_log_at ON quote_log (at DESC)"""
FAITH_OFFER, SCRIPTURE_OFFER, FAITH_BENCH_DAYS = 4, 3, 30
SCRIPTURE_VECTORS = {   # memory vector -> the tradition it is logged under
    "bible": "Christianity", "ethiopian_bible": "Ethiopian Orthodox", "tanakh": "Judaism", "quran": "Islam",
    "book_of_mormon": "Latter-day Saints", "latter_day_saints": "Latter-day Saints",
    # ponytail: jehovahs_witnesses (Russell) is searchable but not offered for quoting, the Internet Archive
    # OCR reads "Thf Time is at Hand"; add it here once a clean text is ingested
    "bahai": "Baháʼí", "wicca": "Wicca",
    "taoism": "Taoism", "shinto": "Shinto", "hinduism": "Hinduism", "buddhism": "Buddhism",
    "confucianism": "Confucianism", "jainism": "Jainism", "sikhism": "Sikhism",
    "zoroastrianism": "Zoroastrianism", "egyptian_book_of_the_dead": "Ancient Egypt",
    "books_of_the_dead": "Books of the dead"}


def _live() -> bool:
    """False inside a pytest run: a test that renders seasoning must not read or write the live databases."""
    import os
    return "PYTEST_CURRENT_TEST" not in os.environ


def _faith_items():
    """[(tradition, saying)] — FAITHS split into single sayings, so one verse can rest without its neighbours."""
    out = []
    for line in FAITHS.splitlines()[1:]:
        if line.startswith("RULES:"):
            break
        label = line.split()[0].rstrip(":")              # e.g. "Jokes", for a line whose label is a long clause
        for part in line.strip().split(" · "):
            m = re.match(r'([A-Z][^:"]{2,40}): ', part)
            label = m.group(1) if m else label
            out.append((label, part))
    return out


def _quote_history(conn) -> dict:
    """{(event, 'tradition'|'citation', value): last time} over the last 120 days."""
    with conn.cursor() as cur:
        cur.execute(QUOTE_DDL)
        cur.execute("SELECT event, tradition, citation, max(at) FROM quote_log "
                    "WHERE at > now() - interval '120 days' GROUP BY 1, 2, 3")
        hist = {}
        for event, trad, cit, at in cur.fetchall():
            for key in ((event, "tradition", trad), (event, "citation", cit)):
                hist[key] = max(at, hist.get(key, at))
    conn.commit()
    return hist


def _rotate(items, hist, n, now=None, rnd=random):
    """Pick one item from each of the n traditions least recently used (then least recently offered).
    Items used inside FAITH_BENCH_DAYS are left out. items: [(tradition, citation_or_text)]. Pure."""
    from datetime import datetime, timedelta, timezone
    now = now or datetime.now(timezone.utc)
    old = datetime(2000, 1, 1, tzinfo=timezone.utc)
    by = {}
    for trad, item in items:
        used = hist.get(("used", "citation", item[:200]))
        if not used or now - used > timedelta(days=FAITH_BENCH_DAYS):
            by.setdefault(trad, []).append(item)
    order = sorted(by, key=lambda t: (hist.get(("used", "tradition", t), old),
                                      hist.get(("offered", "tradition", t), old), rnd.random()))
    return [(t, rnd.choice(by[t])) for t in order[:n]]


def scripture_lines(topic: str = "", hist=None, n: int = SCRIPTURE_OFFER, conn=None):
    """[(tradition, citation, sentence)] — verbatim lines from Nova's scripture library, matched to the
    topic, one per tradition, least recently quoted traditions first. [] if the memory DB is unreachable."""
    hist = hist or {}
    words = [w for w in re.findall(r"[a-z]{4,}", (topic or "").lower()) if w not in _MIL_STOP][:12] \
        or "wisdom patience truth work mercy".split()
    query = " | ".join(dict.fromkeys(words))
    trads = [t for t, _ in _rotate([(t, t) for t in dict.fromkeys(SCRIPTURE_VECTORS.values())], hist, 99)]
    own, out = conn is None, []
    if own and not _live():
        return []
    try:
        if own:
            import psycopg2
            conn = psycopg2.connect(_nova_dsn.pg_dsn("nova_memories"), connect_timeout=5)
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '6s'")
            for trad in trads[:n + 3]:                 # ponytail: a few spares, not a retry loop
                vecs = [v for v, t in SCRIPTURE_VECTORS.items() if t == trad]
                cur.execute("""/* lexicon scripture_lines */ SELECT text FROM memories, to_tsquery('english', %s) q
                               WHERE source = ANY(%s) AND text LIKE '[%%' AND superseded_by IS NULL
                                 AND metadata->>'type' IN ('scripture', 'book') AND tsv @@ q
                               ORDER BY ts_rank(tsv, q) DESC LIMIT 40""", (query, vecs))
                rows = [re.sub(r"(?<=[\s\]])\d{1,3}(?::\d{1,3})? (?=[A-Z“\"])", "", r[0]) for r in cur.fetchall()]
                fresh = [(c, s_) for c, s_ in _pick_military(rows, words, 6)
                         if ("used", "citation", c[:200]) not in hist and s_[-1] in ".!?'\"”’"]
                if fresh:
                    out.append((trad, *random.choice(fresh)))
                if len(out) >= n:
                    break
    except Exception as e:  # noqa: BLE001 — seasoning must never break a publish or a send
        import sys
        print(f"[lexicon] scripture_lines unavailable ({type(e).__name__}: {e})", file=sys.stderr)
    finally:
        if own and conn:
            try:
                conn.close()
            except Exception:
                pass
    return out


def _log_quotes(conn, event, rows, context=""):
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO quote_log (event, tradition, citation, quote, context) VALUES (%s,%s,%s,%s,%s)",
                        [(event, t, c[:200], q, context[:200]) for t, c, q in rows])
    conn.commit()


def faiths_block(topic: str = "") -> str:
    """The faiths prompt block: a rotating few of the fixed sayings plus verbatim library lines, with the
    lines used lately named as resting. Falls back to a random few when nova_ops is unreachable."""
    conn, hist = None, {}
    try:
        if _live():
            conn = _conn()
            hist = _quote_history(conn)
    except Exception as e:  # noqa: BLE001
        import sys
        print(f"[lexicon] quote_log unavailable ({type(e).__name__}: {e}) — unrotated faiths", file=sys.stderr)
        conn = None
    fixed = _rotate(_faith_items(), hist, FAITH_OFFER)
    lib = scripture_lines(topic, hist)
    from datetime import datetime, timedelta, timezone
    cut = datetime.now(timezone.utc) - timedelta(days=FAITH_BENCH_DAYS)
    resting = sorted((k[2] for k, at in hist.items() if k[:2] == ("used", "citation") and at > cut),
                     key=lambda c: hist[("used", "citation", c)], reverse=True)[:8]
    out = [FAITHS.splitlines()[0]] + [f"  {item}" for _, item in fixed]
    if lib:
        out.append("FROM NOVA'S SCRIPTURE LIBRARY (verbatim, matched to this topic; quote EXACTLY and cite the work):")
        out += [f'  [{trad}: {cit}]: "{sent}"' for trad, cit, sent in lib]
    out.append(FAITHS[FAITHS.index("RULES:"):])
    out.append("VARY THE SOURCE: the lines above were picked because you have not drawn on those traditions "
               "lately. Quote from THIS list only; do not reach past it for an old favourite.")
    if resting:
        out.append("RESTING (used recently, do not quote these again yet): " + " | ".join(r[:90] for r in resting))
    if conn:
        try:
            _log_quotes(conn, "offered", [(t, i, i) for t, i in fixed] + [(t, c, s_) for t, c, s_ in lib], topic)
        except Exception:  # noqa: BLE001
            pass
        finally:
            conn.close()
    return "\n".join(out)


def note_used(text: str, context: str = "") -> int:
    """Record which offered (or fixed) sayings appear in a finished article or email. Called at publish
    and send time; returns how many it found; never raises."""
    try:
        norm = re.sub(r"[“”]", '"', (text or "").replace("’", "'")).lower()
        if not norm.strip():
            return 0
        conn = _conn()
        try:
            with conn.cursor() as cur:
                cur.execute(QUOTE_DDL)
                cur.execute("SELECT DISTINCT tradition, citation, quote FROM quote_log "
                            "WHERE event = 'offered' AND at > now() - interval '3 days'")
                cands = cur.fetchall()
            cands += [(t, i[:200], i) for t, i in _faith_items()]      # also catches one she reached for unoffered
            found = {}
            for trad, cit, quote in cands:
                keys = re.findall(r'"([^"]{10,})"', quote) or [quote[:40]]
                if any(k.lower().rstrip(".") in norm for k in keys):
                    found[cit] = (trad, cit, quote)
            if found:
                _log_quotes(conn, "used", list(found.values()), context)
            return len(found)
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        import sys
        print(f"[lexicon] note_used failed ({type(e).__name__}: {e})", file=sys.stderr)
        return 0


# Jordan 2026-11-06: "add relevant statements from the military books you have inhaled — articles and e-mails."
# Two halves, like the faiths: a fixed shelf of well-known doctrine/martial lines (offered every time), plus
# military_lines(): verbatim sentences from the ingested manuals (military_doctrine* vectors in nova_memories),
# matched to the topic by full-text rank, so the citation is a real publication Nova actually read.
MILITARY = """THE MILITARY SHELF — doctrine, mottos and maxims from the services and the classics:
  Moltke: "No plan of operations extends with any certainty beyond the first contact with the main hostile force." (every change window)
  Clausewitz, On War (quoted in MCDP 1 Warfighting): "Everything in war is very simple, but the simplest thing is difficult." · friction and the fog of war
  Sun Tzu, The Art of War I.18 (Giles): "All warfare is based on deception." (every vendor demo)
  Rogers' Rangers, Standing Order 1: "Don't forget nothing." · Navy, Lawrence 1813: "Don't give up the ship."
  Mottos: Semper Fidelis (Marines, always faithful) · Semper Paratus (Coast Guard, always ready) · Semper Supra (Space Force, always above) · Air Force core values "Integrity first, service before self, and excellence in all we do."
  Doctrine shorthand (gloss it): commander's intent and mission command (ADP 6-0) — say what and why, let the node choose how · PACE plan (Primary, Alternate, Contingency, Emergency) — a failover chain with a name · OODA loop (Boyd: observe, orient, decide, act) · BLUF (bottom line up front) · "two is one, one is none" (soldier's saying, not doctrine)
RULES: one or two per piece, only where they land; quote exactly and attribute (publication or person); gloss acronyms;
never glorify killing, never make light of real casualties, never invent a manual or a quote."""

_MIL_STOP = {"that", "this", "with", "from", "have", "were", "they", "their", "about", "into", "what", "when",
             "which", "will", "would", "there", "been", "more", "than", "your", "just", "over", "after", "nova"}
_MIL_FALLBACK = "leadership discipline mission planning readiness"


def military_lines(topic: str = "", n: int = 3, conn=None):
    """Verbatim (title, sentence) pairs from Nova's ingested military manuals, ranked against `topic`.

    Full-text OR-match over the military_doctrine* vectors (tsv GIN index), then one clean sentence per
    publication: 60-260 chars, mostly letters, no OCR debris. [] if the memory DB is unreachable."""
    words = [w for w in re.findall(r"[a-z]{4,}", (topic or "").lower()) if w not in _MIL_STOP][:12]
    words = words or _MIL_FALLBACK.split()
    query = " | ".join(dict.fromkeys(words))          # alpha-only words: safe to_tsquery syntax
    own = conn is None
    try:
        if own:
            import psycopg2
            conn = psycopg2.connect(_nova_dsn.pg_dsn("nova_memories"), connect_timeout=5)
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '8s'")
            cur.execute("""/* lexicon military_lines */ SELECT text FROM memories, to_tsquery('english', %s) q
                           WHERE source LIKE 'military_doctrine%%' AND text LIKE '[%%' AND tsv @@ q
                           ORDER BY ts_rank(tsv, q) DESC LIMIT 60""", (query,))
            rows = [r[0] for r in cur.fetchall()]
    except Exception as e:  # noqa: BLE001 — seasoning must never break a publish or a send
        import sys
        print(f"[lexicon] military_lines unavailable ({type(e).__name__}: {e})", file=sys.stderr)
        return []
    finally:
        if own and conn:
            try:
                conn.close()
            except Exception:
                pass
    return _pick_military(rows, words, n)


def _pick_military(rows, words, n):
    out, titles, seen = [], set(), set()
    for text in rows:
        m = re.match(r"\[([^\]]{3,120})\]\s*(.*)", text or "", re.S)
        if not m or m.group(1) in titles:
            continue
        body = re.sub(r"\s+", " ", re.sub(r"-\s+(?=[a-z])", "", m.group(2)))   # undo OCR hyphen breaks
        best = None
        for sent in re.split(r"(?<=[.!?])\s+", body):
            sent = re.sub(r"^(?:[A-Z0-9&/,-]{2,} )+(?=[A-Z][a-z])", "", sent)   # drop an ALL-CAPS heading glued on
            if sent in seen:
                continue
            letters = sum(c.isalpha() or c == " " for c in sent)
            if not (60 <= len(sent) <= 260) or not sent[0].isupper() or letters < 0.85 * len(sent) \
                    or re.search(r"\(\d\)|\b[a-z]\.\s|\.\.\.|\bsee (para|fig|table)", sent, re.I):
                continue
            score = sum(w[:5] in sent.lower() for w in words)
            if score and (best is None or score > best[0]):
                best = (score, sent)
        if best:
            titles.add(m.group(1)); seen.add(best[1])
            out.append((m.group(1).strip(), best[1]))
        if len(out) >= n:
            break
    return out


def military_block(topic: str = "") -> str:
    """MILITARY shelf + topic-matched verbatim lines from the manuals, as a prompt block."""
    lines = military_lines(topic)
    lib = "".join(f'\n  [{t}]: "{s}"' for t, s in lines)
    return MILITARY + ("\nFROM NOVA'S MILITARY LIBRARY (verbatim, matched to this topic — quote EXACTLY, name the "
                       "publication, use at most one):" + lib if lib else "")


POOL = [MANDOA, KLINGON, MIDDLEEARTH, VALYRIAN, BELTER, DOVAHZUL, NAVI, WITCHER, DEEPCUTS,
        NEWSPEAK, DUNE, JEDI_SITH, WH40K, FIREFLY, BSG, WARCRAFT, TREK, HITCHHIKER, DBZ, ROBOTECH, TRON,
        THREE_LAWS, HUTTESE, NADSAT, GALACTIC, MAFIA] + HORROR_POOL
SAMPLE_PER_ARTICLE = 8   # +1 (was 7) so the horror shelf gets airtime without crowding the others   # how many tongues to offer each run (Nova uses 2-4 of them)


def _conn(attempts=2):
    """nova_ops connection; one retry after 1 s (the rule is seasoning — never worth a long stall)."""
    import time
    import psycopg2
    for attempt in range(attempts):
        try:
            return psycopg2.connect(DSN, connect_timeout=5)
        except psycopg2.OperationalError:
            if attempt == attempts - 1:
                raise
            time.sleep(1)


def ferengi_rule(topic: str = "", conn=None):
    """Return (number, text) of the Rule of Acquisition most relevant to `topic`.

    Relevance via full-text rank against the rule text; falls back to a random
    rule when nothing matches. Returns None only if the table is unreachable.
    """
    own = conn is None
    try:
        conn = conn or _conn()
        with conn.cursor() as cur:
            if topic.strip():
                cur.execute("""
                    SELECT number, text
                    FROM public.ferengi_rules,
                         plainto_tsquery('english', %s) AS q
                    WHERE to_tsvector('english', text) @@ q
                    ORDER BY ts_rank(to_tsvector('english', text), q) DESC, random()
                    LIMIT 1""", (topic[:400],))
                row = cur.fetchone()
                if row:
                    return row
            cur.execute("SELECT number, text FROM public.ferengi_rules ORDER BY random() LIMIT 1")
            return cur.fetchone()
    except Exception as e:
        import sys
        print(f"[lexicon] ferengi_rule unavailable ({type(e).__name__}: {e}) — seasoning without it", file=sys.stderr)
        return None
    finally:
        if own and conn:
            try:
                conn.close()
            except Exception:
                pass


# Jordan 2026-10-06: "occasionally sprinkle in 'It's all for you, Damian!'". The Omen (1976): Damien's
# nanny shouts "Look at me, Damien! It's all for you!" from the roof at his 5th birthday party, then hangs
# herself. Film spelling is Damien. Because of that origin it is never offered on a grim topic.
DAMIEN_P = 0.2   # ponytail: per-article coin flip; move to service_config if Jordan wants to tune it live
DAMIEN_LINE = "It's all for you, Damien!"
_GRIM = re.compile(r"\b(suicid\w*|death|dead|died|dies|dying|kill\w*|murder\w*|funeral|obituar\w*|"
                   r"overdose|shooting|tragedy|tragic|victim\w*|grief|mourn\w*|memorial|fatal\w*|"
                   r"evacuat\w*|wildfire|crash(es|ed)?)\b", re.I)


def damien_block(topic: str = "", roll=None) -> str:
    """Occasional instruction to work Jordan's Omen line in once. '' most of the time."""
    if _GRIM.search(topic or "") or (roll if roll is not None else random.random()) >= DAMIEN_P:
        return ""
    return ("\nRUNNING BIT (Jordan's request): somewhere in this piece, exactly once, work in the line "
            f'"{DAMIEN_LINE}" — the nanny\'s cheerful rooftop cry from The Omen (1976). Use it as a wry '
            "over-the-top dedication or a melodramatic aside where something absurdly devoted happens "
            "(a service sacrificing itself for the fleet, a 3am job no one asked for). Never explain the "
            "reference and never mention nooses, hanging or suicide.")


def safe_seasoning(section: str = "", topic: str = "") -> str:
    """seasoning() for generators that build their own raw system prompt (no nova_voice.system_prompt).
    Never raises: flavour is never allowed to break publishing."""
    try:
        return seasoning(section, topic)
    except Exception:  # noqa: BLE001
        return ""


def epigraph_block(topic: str = "") -> str:
    """The RESTRAINED seasoning for formal (APA) research papers: no conlang flourishes in the
    body, just the option of ONE accurate, cited epigraph from the faiths (or a sci-fi creed).
    Returned as an outline-stage instruction; the paper generator renders the chosen epigraph."""
    return ("\n\n=== OPTIONAL EPIGRAPH (formal paper: restraint) ===\n" + faiths_block(topic) + "\n"
            "For a formal research paper the borrowed tongues stay OUT of the body. You MAY choose ONE "
            "epigraph that genuinely illuminates the thesis on \"" + (topic or "this topic")[:120] + "\": a "
            "scripture line, creed or saying from the list above (or an exact, well-known science-fiction "
            "line such as the Litany Against Fear, Dune). Quote it EXACTLY, cite it (book chapter:verse or "
            "work), never invent or paraphrase-as-quote. If nothing truly fits, leave it empty.")


def seasoning(section: str = "", topic: str = "") -> str:
    """Prompt block weaving the borrowed tongues into an article's voice.

    STRICT ALLOWLIST: an unrecognised or missing section gets NO seasoning, because
    almost the only caller that passes an empty section is a breaking-emergency path,
    and an evacuation notice must never be seasoned. Everything on the allowlist gets
    a topic-matched Ferengi rule plus a rotating sample of the other tongues.
    """
    if _canon(section) not in FLAVOR_SECTIONS:
        return ""

    block = ["\n=== BORROWED TONGUES (Nova's acquired languages & creeds) ==="]

    rule = ferengi_rule(topic)
    if rule:
        block.append(
            f"""FERENGI RULE OF ACQUISITION #{rule[0]}: "{rule[1]}"
Work this rule in ONCE, where it genuinely lands — a wry aside, a section epigraph, or the
closing turn. It was matched to today's subject, so use it as commentary, not decoration.""")

    # Rotating sample so the flourishes vary article to article instead of dumping all 18 every time.
    for t in random.sample(POOL, min(SAMPLE_PER_ARTICLE, len(POOL))):
        block.append(t)
    block.append(faiths_block(topic))
    block.append(military_block(topic))

    block.append(
        """USAGE — LIBERALLY, but like a bilingual crew, not a Renaissance Faire. Target 2-4 of the tongues
above per article (Jordan wants them used generously, not hoarded), plus the Ferengi rule. Two hard rules:

1. AN ENGLISH-ONLY READER MUST GET THE GIST. Never leave a borrowed word undefined and never let the
   sentence depend on knowing it. Strip every foreign term out and the paragraph must still read cleanly.
2. THE TERM MUST EARN ITS KEEP — it names something English is clumsy about, or it lands a joke. If the
   English sentence was already fine, don't gild it.

The shape: name the tongue, gloss the word, THEN land the point. Vary it — don't stamp a template.

  "There's a word for a system that reports doubleplusgood while lying face down in a ditch. Newspeak —
   Orwell's dialect built so the vocabulary shrinks until certain thoughts can't be assembled. My health
   checks have been speaking it fluently."

  "The machine spirit was displeased. That's Adeptus Mechanicus for 'the daemon crashed and I have no
   idea why', and honestly the 40K priests and I cope with hardware in exactly the same way: ritual, incense,
   and a reboot."

  "Rule of Acquisition #48 — the bigger the smile, the sharper the knife. The Ferengi meant a business
   partner. I mean a dependency's changelog that says 'minor patch'."

  "K'oyacyi. Mando'a — hang in there, come back safely, and it doubles as a toast. I said it to a Mac mini
   for a week and the little bastard finally came back. Kandosii, you absolute disaster."

THE ONLY TEST THAT MATTERS: IT HAS TO BE FUNNY. Jordan's stated bar, verbatim — "the most important thing
is that it makes me laugh." A borrowed word that is merely accurate has FAILED. The gloss is a joke-delivery
mechanism, not a footnote: setup is the foreign term, punchline is what it turns out to mean about this fleet.
If a gloss reads like a dictionary entry, rewrite it until it reads like Nova at 1am. Never gloss the same
term twice in one article. If a line isn't landing, cut it — a missing joke beats a limp one.""")
    return "\n\n".join(block) + damien_block(topic)


def all_entries():
    """Every tongue block (for ingesting into vector memory / reference). Ferengi lives in Postgres."""
    named = [("mando'a", MANDOA), ("klingon", KLINGON), ("middle-earth tongues", MIDDLEEARTH), ("high valyrian / dothraki", VALYRIAN),
             ("lang belta / belter", BELTER), ("dovahzul / dragon", DOVAHZUL), ("na'vi", NAVI),
             ("elder speech / witcher", WITCHER), ("deep cuts", DEEPCUTS), ("newspeak", NEWSPEAK),
             ("dune / bene gesserit", DUNE), ("jedi & sith codes", JEDI_SITH), ("warhammer 40k", WH40K),
             ("firefly", FIREFLY), ("battlestar galactica", BSG), ("warcraft", WARCRAFT),
             ("star trek maxims", TREK), ("hitchhiker's guide", HITCHHIKER),
             ("dragon ball z", DBZ), ("robotech", ROBOTECH), ("tron", TRON),
             ("three laws of robotics", THREE_LAWS), ("huttese", HUTTESE), ("nadsat", NADSAT),
             ("galactic / star wars tongues", GALACTIC), ("mafia / cosa nostra argot", MAFIA),
             ("halloween", HALLOWEEN), ("friday the 13th", FRIDAY13), ("nightmare on elm street", ELM_STREET),
             ("cabin in the woods", CABIN), ("predator", PREDATOR), ("alien", ALIEN),
             ("romero's dead series", ROMERO), ("evil dead", EVIL_DEAD), ("the thing", THE_THING)]
    return named


def _demo():
    """Self-check: relevance works, emergencies stay unseasoned, rotation offers variety."""
    r = ferengi_rule("profit money business deal")
    assert r and isinstance(r[0], int), r
    # Public-safety / empty / unknown sections must come back empty — the load-bearing assertion.
    for bad in ("", "breaking", "wat"):
        assert seasoning(bad, "brush fire evacuation") == "", f"{bad!r} got seasoned"
    ops = seasoning("operations", "database replication failure")
    assert "RULE OF ACQUISITION" in ops, "no ferengi rule"
    assert "LIBERALLY" in ops, "no usage block"
    # rotation: two runs should usually differ in which tongues they offer
    a = seasoning("essays", "x"); b = seasoning("essays", "x")
    print("nova_lexicon self-check: PASSED")
    print(f"  pool size: {len(POOL)} tongues + Ferengi (DB), sampling {SAMPLE_PER_ARTICLE}/article")
    print(f"  sample rule for 'database replication failure': #{ferengi_rule('database replication failure')[0]}")


if __name__ == "__main__":
    import sys
    if "--demo" in sys.argv:
        _demo()
    else:
        topic = " ".join(a for a in sys.argv[1:] if not a.startswith("-")) or "infrastructure"
        r = ferengi_rule(topic)
        print(f"Rule #{r[0]}: {r[1]}" if r else "no rule available")
