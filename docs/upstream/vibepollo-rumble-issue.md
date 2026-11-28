# Draft: Vibepollo issue (not submitted yet)

Status: draft for review. **Not reproduced on a current version yet**, so
don't file it as is.

What's known:

- It happened on Vibepollo 2.0.6 with the gamepad type set to *Vibepollo
  Virtual Gamepad (automatic)* (`gamepad = vhf`), which creates a *VHF
  DualSense*.
- After updating to 2.23.4 the `gamepad` line was gone from the config, and
  with the type on automatic every session since then created a *DualShock 4
  through ViGEmBus* ("Gamepad 0 will be DualShock 4 controller (auto-selected
  by client-reported type)"). Rumble stopped sticking, but that path never
  goes through the VHF feedback code, so the bug wasn't fixed as far as we
  know, just avoided.

Before filing:

1. Update to the newest Vibepollo (2.23.6 is offered; 2.23.4 is a prerelease
   build).
2. Set the gamepad type to *Vibepollo Virtual Gamepad (automatic)*
   (`gamepad = vhf`) and confirm the log says "VHF gamepad 0 created as a
   DualSense controller".
3. Set `min_log_level = debug` (prerelease builds already default to debug;
   release builds don't), play until something vibrates, and check whether
   the rumble stops.
4. If it sticks, paste the fresh "VHF feedback poll summary" lines below and
   file it. If it doesn't, drop this draft.

## Title

VHF DualSense: rumble never stops after the first in-game vibration (stop is deduplicated)

## Body

**Setup**

- Vibepollo (version: fill in) on Windows 11, gamepad type *Vibepollo
  Virtual Gamepad (automatic)* (`vhf`), which creates a *VHF DualSense*. The
  "DualSense USB audio and haptics" transport is not installed.
- Client: stock Moonlight (moonlight-qt) on Linux (Raspberry Pi 5), physical
  DualSense over Bluetooth, driven through SDL's HIDAPI driver. Adaptive
  triggers work.

**What happens**

The first in-game vibration (a hit or an explosion) starts rumble on the
client, and it never stops until the session ends. With the gamepad type on
automatic (a DualShock 4 through ViGEmBus) it doesn't happen.

**Log** (`min_log_level = debug`), one session on 2.0.6 (replace with a
current one):

```
02:31:04 Info:  VHF gamepad 0 created as a DualSense controller
02:31:06 Debug: VHF feedback poll summary: driver_slot=0 has_rumble_observation=true event_type=5 payload_bytes=32 client_index=0 low=0 high=0 outcome=raise_attempted decoded=1 ...
02:31:26 Debug: VHF feedback poll summary: driver_slot=0 has_rumble_observation=true event_type=5 payload_bytes=32 client_index=0 low=15360 high=9728 outcome=raise_attempted decoded=6 raise_attempts=1 deduplicated=5 ...
02:31:32 Info:  CLIENT DISCONNECTED
02:31:32 Info:  VHF gamepad 0 (a DualSense controller) feedback discarded by the driver this session: none
```

At 02:31:26 the game had written six feedback reports. One was forwarded to
the client (the nonzero rumble, low=15360 high=9728), and the other five were
deduplicated. No zero rumble was ever forwarded after it, so the client kept
rumbling until the session ended at 02:31:32.

**Guess**

2.0.0-beta.3 "Preserved existing PlayStation rumble and trigger feedback when
games sent partial actuator updates." If the game stops rumble with a report
that doesn't set the motor-valid flag (or clears the rumble-emulation flag
instead of writing zero motors), Vibepollo may treat the stop as a partial
update, keep the old motor values, and deduplicate it.

**Expected**

When the game stops rumble, the client receives low=0 high=0.

**Workaround**

Turning off "Forward controller rumble", or using the DualShock 4 type
(no adaptive triggers then).
