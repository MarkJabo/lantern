# HDMI-CEC behaviour spec

What Lantern must and must not put on the HDMI-CEC bus, in every situation.
This is the normative spec: where the code differs, the code is wrong (or the
spec needs a deliberate change). Places where the current code may differ are
marked Examples use illustrative addresses: Lantern at physical address `2.0.0.0`
(logical address 8), another playback device ("the box", e.g. an Apple TV) at
`3.0.0.0` (logical address 4), an audio system (soundbar) at logical address 5.

## 1. Terms

| Term | Meaning |
|---|---|
| **Claim message** | Any message that can wake the TV or change its input: Image View On (0x04), Text View On (0x0D), Active Source (0x82), Set Stream Path (0x86), Routing Change (0x80), Routing Information (0x81), User Control Pressed with Power / Power On / Input Select codes, System Audio Mode Request (0x70, can wake a soundbar). |
| **Query** | A message that asks and changes nothing: Request Active Source (0x85), Give Device Power Status (0x8F), Give Audio Status (0x71), Give OSD Name (0x46), polls. |
| **Protocol answer** | Active Source sent because the bus asked (Request Active Source, or the TV's Set Stream Path naming Lantern). Allowed only under rule R3. |
| **User action** | (a) a controller button press read by Lantern's input bridge from the device itself; (b) a keyboard key; (c) a controller being turned on (it was away ≥ 30 s, or Lantern turned it off for idling), or a USB controller being plugged in; (d) an explicit choice in Lantern's UI (launch a game, Wake with "switch input", Settings → TV connection → On / Off, Sleep). Not user actions: browser-reported input, TV/soundbar remote keys, timers, service start, update, rollback, reboot, kiosk restart, HDMI hotplug, a controller link that drops and comes back within 30 s, any CEC message. |
| **Awake / screensaver / asleep** | Lantern's power state (`lib/lantern_power.py`). Screensaver = idle. Asleep = TV told to standby or left alone, UI dimmed; persists across restarts. |
| **Engaged** | Awake, and a user action (or a TV-remote key that reached Lantern over CEC) has happened since Lantern last left screensaver/asleep. A wake caused by a CEC message alone (the TV naming Lantern's input) is awake but not engaged. |
| **Mode** | `launcher`, `stream` (Moonlight running, launcher closed), `moonlight` (Moonlight's classic UI), `off` (desktop / terminal), from `~/.local/state/lantern/mode`. |
| **TV shows Lantern (confirmed)** | Since the TV last came out of standby and since Lantern last (re)gained a valid physical address: the most recent input event names Lantern, and it was either the TV's own Set Stream Path / Routing Change / Routing Information naming `2.0.0.0`, or Lantern's own Active Source sent for a user action. Cleared by: another device's Active Source, the TV naming another input, the TV's unprompted Active Source `0.0.0.0`, Standby, power status "standby", physical address loss, an HDMI disconnect, a listener restart. Inferences ("a game started from Lantern") do not confirm. |
| **TV input known elsewhere** | The most recent input event names another physical address (or the TV itself). |

Timing constants (normative values; code constants in parentheses):

| Name | Value | Use |
|---|---|---|
| `ANSWER_DELAY` | 3 s (`_announce_later` delay=3.0) | Wait before answering Set Stream Path naming Lantern. |
| `CLAIM_LOOKBACK` | 10 s | Another device's Active Source this long *before* the TV names Lantern also cancels the answer. |
| `TV_WAKE_WINDOW` | 10 s | A Set Stream Path / Routing message within this long of the TV leaving standby (or of Lantern regaining its physical address) is "the TV waking on its last input", never a choice of Lantern. |
| `TV_POWER_FRESH` | 90 s | A TV "on" reading older than this is unknown (TVs often go to standby silently); the TV is polled every 30 s in every state. |
| `ECHO_WINDOW` | 3 s | Tracking only: a device's Active Source this soon after the TV named a different input, on a TV that was already on, is treated as a stale echo for input tracking. It never makes Lantern send anything. |
| `ANNOUNCE_MIN_GAP` | 2 s | At most one protocol answer per gap. |

## 2. Core rules

- **R1 Claims need a user action.** Lantern sends a claim message only as the direct result of a user action, and only messages that serve it: Image View On to the TV, Active Source broadcast, and (with "Turn off all HDMI devices on sleep" on) System Audio Mode Request to the audio system.
- **R2 Another device always wins.** Another device's Active Source (other than the audio system's) is final. Lantern never answers it, never re-sends its own Active Source because of it, and cancels any pending protocol answer. While screensaver or asleep, Lantern never sends Active Source, Image View On or any other claim, not even as a protocol answer.
- **R3 Protocol answers only when they cannot switch input.** Lantern may broadcast Active Source without a user action only when all hold at send time: Lantern is engaged; mode is `launcher` or `stream`; the TV shows Lantern (confirmed) and is not in standby; no other device's Active Source was heard in the last `CLAIM_LOOKBACK` or since the triggering message; the trigger is not inside `TV_WAKE_WINDOW`. Otherwise it stays silent (the TV keeps whatever it shows).
- **R4 Queries are always allowed** (startup, restarts, polling), as long as they are queries. A query never counts as evidence that the TV shows Lantern unless the TV itself names Lantern's address.
- **R5 Standby only for Lantern's own screen.** Lantern sends Standby only for an explicit Sleep, the sleep timer, idle sleep or the safety net, and only when the TV is not known to show another input (section 6).
- **R6 Registration is not a claim.** Registering (claiming a logical address) and the kernel's automatic messages that follow are allowed at any time. Re-registration never sends Active Source or Image View On.
- **R7 Everything is logged** (section 8).

## 3. What Lantern sends, message by message

| Opcode | To | Allowed when | Never |
|---|---|---|---|
| Image View On 0x04 | TV (0) | Part of tv_on for a user action (R1). | On start, restart, update, hotplug, timer, any CEC message. |
| Active Source 0x82 | broadcast | tv_on for a user action; protocol answer under R3. | While screensaver/asleep; after another device's claim without a new user action; on (re)registration. |
| System Audio Mode Request 0x70 | audio system (5) | Only together with a user-action tv_on, when "Turn off all HDMI devices on sleep" is on. | Alone, or on wake by CEC/remote. |
| Standby 0x36 | broadcast or TV | Section 6 only. Broadcast only with "Turn off all HDMI devices on sleep" on. | When the TV is known to show another input (except an explicit Settings → TV connection → Off). |
| Request Active Source 0x85 | broadcast | Query: listener start, power logic checks. | — |
| Give Device Power Status 0x8F | TV (0), audio (5) | Query (TV poll every 15 s while awake/screensaver in launcher). | — |
| Give Audio Status 0x71, Give OSD Name 0x46 | audio (5) | Volume backend probe. | — |
| User Control Pressed/Released 0x44/0x45 | audio (5) | Volume Up / Volume Down / Mute only, for a volume key or the Volume control. | Power, Power On, Input Select or any other key code; any other destination. |
| Inactive Source 0x9D, Set Stream Path, Routing Change/Information, Text View On, Menu Status, Deck Status | — | — | Lantern never sends these. |
| Report Power Status 0x90 | requester | May answer a Give Device Power Status addressed to it ("on" awake/screensaver, "standby" asleep). Cannot switch input. | — |

Feature Abort for other directed messages: see section 4.

## 4. The kernel and the adapter

- Lantern registers with `cec-ctl -d N --playback --osd-name Lantern` only when the adapter isn't already set up as Lantern (a restart or update keeps the kernel's setup; registering again would drop the address and claim it anew). It then asks for logical address 8 (`_prefer_address`), but the kernel starts its search at 4 regardless, so Lantern can end up at 4 when a streaming box that wants 4 is asleep; that is logged. Lantern therefore recognises its own Active Source by its physical address, not its logical address.
- The Pi 5's vc4 CEC adapter holds one logical address and has no monitor-all capability. Lantern hears only broadcasts and messages addressed to its own logical address. Directed traffic between other devices (e.g. the box's Image View On to the TV, the TV's Give Device Power Status to the box) is invisible to it.
- Messages the Linux CEC core sends by itself (drivers/media/cec/core/cec-adap.c), none of which can switch input:

| Situation | Core sends |
|---|---|
| Claiming a logical address (start, re-configure, physical address regained) | Polls to candidate addresses; Report Features (CEC 2.0); Report Physical Address (broadcast); Device Vendor ID (cec-ctl sets the HDMI vendor ID by default). |
| Give Physical Address | Report Physical Address |
| Get CEC Version | CEC Version |
| Give Device Vendor ID | Device Vendor ID, or Feature Abort (no vendor ID) |
| Give OSD Name | Set OSD Name "Lantern" |
| Give Features | Report Features (CEC 2.0) or Feature Abort |
| Abort | Feature Abort (Refused) |
| User Control Pressed/Released | Nothing on the bus; key events on the CEC input device (RC passthrough), read by Lantern as "remote". |
| Any other directed opcode | Feature Abort (Unrecognized opcode), but only if no follower filehandle is open. Lantern's listener (`cec-ctl --wait-for-msgs`) is a follower, so Lantern answers Give Device Power Status itself and Feature-Aborts deck, menu, tuner and play requests. |

  The core never sends Active Source, Image View On, Text View On, Routing Change/Information or Set Stream Path on its own.
- Physical address loss: when the TV drops hotplug (long standby on many TVs, input switches on some), the driver sets the physical address to `f.f.f.f`; the core un-claims the logical address, keeping its configuration. When the address comes back, the core claims again (last address first) and broadcasts Report Physical Address. That automatic reclaim is the whole of "re-registration": Lantern adds nothing to it except, if needed, another `_prefer_address` pass. Neither sends Active Source.

## 5. Input tracking (what heard messages mean)

Lantern's model, updated by `heard()` (`lib/lantern_cec.py:237-309`). Tracking never sends anything by itself; only the cases below may.

| Heard | From | Effect on model |
|---|---|---|
| Active Source X | TV (0), unprompted | Active input = X (usually `0.0.0.0`: tuner/apps). TV on. |
| Active Source X | TV, within 3 s of Lantern's own Request Active Source | Ignored (the TV names itself when asked). |
| Active Source X | audio system (5) | Ignored. |
| Active Source X | any other device | Active input = X; cancels any pending answer; clears "TV shows Lantern"; ends Lantern's ownership of the TV (section 6). Echo rule (`ECHO_WINDOW`) may only affect tracking. |
| Set Stream Path / Routing Change (new addr) / Routing Information X | TV | Active input = X; TV on. If the TV was in standby or Lantern's physical address was just regained, mark TV woke now. |
| Inactive Source X | anyone | If X is the active input: active input unknown. |
| Standby | anyone, broadcast | TV standby; active input unknown. |
| Report Power Status | TV | TV on / standby. |
| Physical address becomes `f.f.f.f`, HDMI disconnect, listener restart | — | Active input unknown, TV power unknown. |

## 6. Standby rules

| Reason | Sends | Condition |
|---|---|---|
| Menu → Sleep (user action) | Standby, broadcast if "Turn off all HDMI devices on sleep", else to TV | The menu is on screen, so the TV shows Lantern. |
| Sleep timer | Same | Only if the TV is not known to show another input; otherwise Lantern sleeps silently. |
| Idle sleep (sleep_after) | Same | Lantern owns the TV (turned it on for a user action and nothing has happened since: no other device's claim, no input change, no HDMI drop, no TV remote) or the TV confirms Lantern; and no playback device answers a Request Active Source with another address. Otherwise: screensaver only ("dormant"), nothing sent. |
| Safety net (awake 3 min unconfirmed) | Same | Same conditions as idle sleep. |
| TV turned off (poll says standby) | Nothing | Lantern sleeps. |
| Settings → TV connection → Off | Standby as chosen | Explicit user action. |
| Screensaver | Nothing | Never sends anything. |
| During `stream` | Nothing (except the sleep timer, which ends the stream first) | — |

## 7. Cases

Unless stated, "send nothing" means no claim message and no Standby; queries per R4 are allowed. Every case is logged per section 8.

### Startup, restart, update

**C-01 Pi boot or Lantern service restart, Lantern awake, TV on.** Send: registration only (polls, Report Physical Address, Report Features by the kernel), then Request Active Source (query) once the listener runs. State: active input from answers (the TV's answer to the query ignored); awake but not engaged, safety net armed. Must not: Image View On, Active Source, Standby (the safety net leaves the TV alone unless the TV confirms Lantern).

**C-02 Restart or `lantern update` while asleep (any time since sleeping).** Send: registration and query only. State: stays asleep (`power.json`). Must not: anything else, even if the TV names Lantern's input while restarting.

**C-03 Restart during a stream (memory guard, crash).** Send: nothing; the adapter keeps its address (`lib/lantern-api.py:2300-2301`). State: mode `stream`. Must not: registration, Image View On, Active Source.

**C-04 Start with the TV off or unplugged (physical address `f.f.f.f`).** Send: nothing until the TV supplies a physical address; then registration only (kernel reclaim or Lantern's register). Must not: Active Source when the address appears.

**C-05 Already-connected controllers at start.** A controller that was connected before Lantern started is not a user action. Must not: wake from sleep or send claims.

### TV power and hotplug

**C-06 Short TV-off (Standby, hotplug kept).** Heard: TV's Standby broadcast (or a "standby" power poll). Send: nothing. State: TV standby, active input unknown; awake in launcher → asleep (C-33). Must not: anything on the TV's return unless a user action.

**C-07 Long TV-off (hotplug dropped, `f.f.f.f`, logical address lost).** Send while off: nothing (cannot). On the TV's return: the kernel's reclaim only (Report Physical Address etc.). State: everything learned before the loss is void (TV power unknown, input unknown, ownership ended); `TV_WAKE_WINDOW` starts at the reclaim. Must not: Active Source or Image View On on reclaim; a protocol answer based on pre-loss knowledge.

**C-08 Standby broadcast by another device** (e.g. the box turning everything off). Same as C-06.

**C-09 Standby addressed to Lantern only.** Send nothing. Lantern may go to sleep without touching the TV (`tv=False`).

### TV turned on with its own remote

**C-10 TV on, on Lantern's input, Lantern asleep.** Heard: typically Request Active Source and/or Set Stream Path / Routing Information `2.0.0.0` inside `TV_WAKE_WINDOW`. Send: nothing. State: Lantern may wake its screen (awake, not engaged). Must not: Active Source (answer or delayed), Image View On, System Audio Mode Request.

**C-11 TV on, on Lantern's input, Lantern awake (or screensaver).** Send: nothing during `TV_WAKE_WINDOW`. A later Request Active Source may be answered only under R3 (engaged and confirmed).

**C-12 TV on, on another input.** Send: nothing in any Lantern state. State: input elsewhere (once announced). Lantern stays in its state; idle sleep will not turn the TV off.

### Another device turns on or claims the input

**C-13 One Touch Play while the TV is off; TV wakes on the box's input.** Heard: Active Source `3.0.0.0` from LA 4 (Image View On is directed, so unseen). Send: nothing. State: input = box; any pending answer cancelled.

**C-14 One Touch Play while the TV is off; TV wakes on Lantern's input first.** Heard, in either order within seconds: TV's Set Stream Path / Routing Information `2.0.0.0` and the box's Active Source `3.0.0.0`. Send: nothing, in every Lantern state, whatever the order. State: input = box. If Lantern was asleep and woke its screen on the TV's message, it is not engaged. Must not: Active Source at any delay.

**C-15 Box claims while the TV is on and showing Lantern; Lantern awake, screensaver or asleep.** Send: nothing. State: input = box; ownership ended; a pending answer cancelled. Must not: re-claim, now or on the next Request Active Source.

**C-16 Box claims shortly after the TV named Lantern (TV already on).** Tracking may treat it as an echo (`ECHO_WINDOW`), but Lantern sends nothing because of it, and the pending answer is cancelled.

**C-17 Box claims during a stream.** Send: nothing. The next controller press may switch back (C-27).

**C-18 Audio system Active Source.** Ignored for tracking and cancelling; send nothing.

### Bus queries and routing

**C-19 Request Active Source (from the TV or any device).** Answer with Active Source only under R3. Otherwise send nothing (this includes TV just woken, Lantern screensaver/asleep, input unknown or inferred, TV standby).

**C-20 Set Stream Path naming Lantern.** Outside `TV_WAKE_WINDOW`, engaged: wait `ANSWER_DELAY`, then answer under R3. Not engaged (screensaver, asleep, or woken by this message): wake the screen if asleep, send nothing.

**C-21 Set Stream Path naming another address.** Update tracking; send nothing.

**C-22 Routing Change / Routing Information.** Update tracking (from the TV only); if it names Lantern, Lantern may wake its screen. Never answered with Active Source.

**C-23 Inactive Source.** Update tracking. Lantern never sends Inactive Source (it would invite the TV to change input), and never claims in response.

**C-24 Give Device Power Status / other directed queries to Lantern.** Answer only with non-claim replies (Report Power Status, Feature Abort); kernel-handled ones per section 4.

### User presses

**C-25 Controller or keyboard press while asleep.** Send: Image View On (TV), Active Source (broadcast), System Audio Mode Request (audio, if the setting is on). State: awake, engaged, owns the TV; the waking press is swallowed. Applies whatever the TV shows: a press on a sleeping Lantern is a request for Lantern (R1). Wake-on-LAN for the host may follow.

**C-26 Press while awake in the launcher.** Non-Home buttons: send nothing. Home / PS / Xbox: send nothing if the TV shows Lantern (confirmed or inferred); otherwise tv_on (known elsewhere, unknown, or standby).

**C-27 Press during a stream.** TV shows Lantern or unknown-but-likely (HDMI up, not standby): send nothing. TV known elsewhere or HDMI dropped: tv_on, at most once per 5 s; the press still reaches the game. Note: a bumped controller can take the TV back from the box; this is accepted under R1.

**C-28 Press during screensaver.** Wake, engaged. Home: as C-26 (tv_on only if the TV doesn't already show Lantern). Other buttons: send nothing.

**C-29 Controller turned on.** Asleep and away ≥ 30 s, or turned off by Lantern for idling: as C-25 (trigger "reconnect"). Link back within 30 s: nothing, stays asleep. Awake/screensaver: wake the screen; tv_on only after an idle turn-off and if the TV doesn't show Lantern.

**C-30 TV-remote key (User Control Pressed to Lantern).** Never a claim trigger. Asleep: wakes the screen only if the TV shows Lantern; send nothing. Screensaver: dismiss it. Ends Lantern's ownership of the TV. May make Lantern engaged (the TV is routing keys to it).

**C-31 Volume keys / Volume control.** User Control Pressed/Released Volume Up/Down/Mute to the audio system, Give Audio Status. Nothing else.

**C-32 Explicit UI actions.** Launching a game from the launcher: nothing extra (the TV already shows Lantern; tracking may infer it). Wake with "switch input", Settings → TV connection → On: tv_on. Settings → TV connection → Off: Standby. Re-check / HDMI-CEC turned on in Settings: registration only.

### Lantern going idle or to sleep

**C-33 TV turned off with its remote, Lantern awake in launcher.** Send nothing; Lantern sleeps (`tv=False`).

**C-34 Screensaver starts.** Send nothing. From here until engaged again, no Active Source of any kind.

**C-35 Idle sleep.** Per section 6. When conditions fail, stay in screensaver ("dormant") and send nothing.

**C-36 Moonlight classic UI (`moonlight`) and desktop (`off`) modes.** Idle, safety net and stream rules don't run. Send only for explicit user actions; protocol answers not sent.

### Settings

**C-37 "Control the TV (HDMI-CEC)" off.** Send nothing at all (no tv_on, standby, polls or answers). Turning it on: registration only.

## 8. Diagnostics: CEC bus log

Lantern keeps `~/.local/state/lantern/cec.log` (local to the Pi, never in the repo), size-capped with one rotated file (e.g. 2 × 1 MB).

One line per event, each with wall-clock ISO time (ms) and monotonic seconds:

- **Heard:** raw bytes, initiator → destination (logical addresses), decoded opcode and operands (physical addresses, power state, UI command), and what Lantern did with it (tracked, ignored as echo, ignored as audio system, ignored as answer to own query, cancelled pending answer).
- **Sent:** raw bytes, decoded, destination, reason and trigger (user action kind, protocol answer, query, registration), cec-ctl exit code and whether it was ACKed or NACKed.
- **Suppressed:** every claim or answer Lantern decided not to send, with the rule (R2/R3/R5) and the failing condition.
- **State snapshot** on each send or suppression: power state, engaged, mode, TV power, active input and who announced it, physical address, logical address.
- **Adapter events:** physical address changes (including `f.f.f.f`), logical address claimed or lost, HDMI connect/disconnect, listener start/stop, registration attempts.

Because of the vc4 limits (section 4) the log cannot show directed traffic between other devices. For a full picture (e.g. whether the box's Image View On reached the TV), use a second adapter that supports monitor-all.

## 9. Outside Lantern's control

These settings decide whether pressing Home on a streaming box switches the TV, whatever Lantern does:

- **TV CEC master switch** (often under a brand name like Anynet+, Bravia Sync or SimpLink): must be on; some TVs turn it off after a firmware update or factory reset.
- **TV "auto input switching" / "device auto power on" / "TV auto power on"** (sometimes separate items): must allow devices to turn the TV on and to switch its input. Some TVs only switch on Active Source if this is on.
- **TV deep / eco / quick-start standby:** in the deepest standby some TVs stop listening to CEC or drop hotplug, so the first Image View On after a long off is lost, or answered only after a delay. Turning on quick start / fast start / "network standby" keeps CEC alive.
- **TV device list refresh:** after a long off, some TVs rebuild their CEC device list and ignore claims until done; a device list or "search for devices" option in the CEC menu forces it.
- **Streaming box CEC settings:** "Control TVs and Receivers" (or "Switch input with HDMI-CEC", "Turn on TV with remote") must be on. Some boxes also have "Switch input on wake" or similar; some only send One Touch Play when they wake from sleep, not when already awake.
- **Audio system:** a soundbar on ARC that claims Active Source or acts as an HDMI switch can confuse some TVs; its "CEC / HDMI control" and "auto input" settings matter.
- **Power cycling:** unplugging the TV for a minute clears a stuck CEC state on many TVs.

## 10. Audit findings and fixes

An audit of the code against this spec (1–13), then an independent review of the fixed code (14–20), found these; all are fixed and covered by `tests/test_cec_spec.py`.

| # | Finding | Fix |
|---|---|---|
| 1 | Wake race: the TV waking on Lantern's input could make Lantern answer with Active Source 3 s later and take the screen from the device that woke it (an earlier claim didn't cancel; the TV's message made Lantern "awake"; a wake was only noticed from a known standby). | Routing within `TV_WAKE_WINDOW` of a wake (or with TV power unknown) is never answered and never confirms Lantern; it doesn't override a claim from the last `CLAIM_LOOKBACK`; any claim since or just before scheduling cancels the answer; a wake by the TV's message isn't "engaged" and sends no Wake-on-LAN. |
| 2 | Request Active Source answered from stale or guessed knowledge. | Answers need R3 in full: engaged, mode launcher/stream, the TV itself confirmed Lantern, TV known on, no recent claim, not waking. |
| 3 | Physical-address loss, HDMI drop and listener restart didn't clear what Lantern knew. | All three make input and power unknown; a returning address starts the wake window and updates Lantern's addresses. |
| 4 | Controllers already connected at start counted as turned on (a restart while asleep could turn the TV on). | The first USB scan only records; controllers reporting in within 45 s of start (monotonic clock) aren't presses. |
| 5 | Standby while another device was on screen (sleep timer; ownership kept after another device's claim). | Any other device's claim ends ownership; every Standby but the menu's needs the TV not known elsewhere; Settings → Off respects "Turn off all HDMI devices". |
| 6 | "Control the TV" off didn't stop answers. | Answers and the start-up question check the setting. |
| 7 | Registration ran twice at start, each dropping and re-claiming the address. | Skipped when the adapter is already set up as Lantern. |
| 8 | Lantern's own query made the TV's answer look like an announcement. | `active_source()` marks the question. |
| 9 | Directed queries went unanswered (the listener is a follower). | Report Power Status and Feature Abort, as in section 3. |
| 10 | No registration when the TV appears after start. | Registers when the adapter reports an address. |
| 11 | Home from the screensaver always switched input. | Only when the TV isn't known to show Lantern. |
| 12 | Settings → On didn't record ownership. | It does. |
| 13 | No bus log. | `cec.log` with HEARD / SENT / NOTE (decisions, with a state snapshot) / EVENT lines. |
| 14 | With TV power stale ("on" after a silent TV-off), the TV waking on Lantern's input after a box's One Touch Play confirmed Lantern; a later question was answered. | A TV message naming Lantern within `CLAIM_LOOKBACK` of another device's claim never overrides it or confirms Lantern, waking or not. |
| 15 | Ownership survived sleep and Standby, so a later safety-net or idle Standby could turn off a TV someone else turned on. | Sleep, a heard Standby, a "standby" power report and losing track of the TV all end ownership. |
| 16 | A keyboard volume key woke Lantern from sleep and claimed the TV. | Volume keys are their own kind of input: they never wake, claim, or count as using Lantern. |
| 17 | A box sharing Lantern's logical address could never win. | Lantern's own Active Source is recognised by physical address only. |
| 18 | A box's claim heard while Lantern's own Active Source was being sent was overwritten. | Lantern's claim only updates tracking if no other claim arrived meanwhile. |
| 19 | Controller timings on the wall clock (jumps at boot); USB pads dropping out briefly, and controllers reconnecting by themselves right after an idle turn-off, counted as turned on. | Monotonic clock; USB pads get the same 30 s rule as Bluetooth; an idle turn-off needs 3 s away. |
| 20 | After an echo, the sleep timer could broadcast Standby over the box; idle sleep ignored the TV having chosen Lantern. | Standby (other than the menu's) is skipped if another device claimed since the TV last showed Lantern; the TV's own confirmation counts for idle sleep and the safety net. |
| 21 | (Re-review) Lantern's "TV is on" went stale when the TV went to standby silently, so the TV waking on its last input could still count as choosing Lantern (an answer 3 s later, or a safety-net Standby). | "On" expires after 90 s; the TV is polled every 30 s in every state (a query); a controller reconnecting within 2 minutes of the Pi booting isn't a press. |
