# Draft: Vibepollo issue (not submitted yet)

Status: draft for review. File it only if rumble still sticks on the current
Vibepollo (it seemed fixed after updating from 2.0.6 to 2.23.4). Before filing,
reproduce once more with `min_log_level = debug` and paste the fresh log lines.

## Title

VHF DualSense: rumble never stops after the first in-game vibration (stop is deduplicated)

## Body

**Setup**

- Vibepollo 2.0.6 on Windows 11, gamepad type automatic (`vhf`), which creates
  a *VHF DualSense*. The "DualSense USB audio and haptics" transport is not in
  use.
- Client: stock Moonlight (moonlight-qt) on Linux (Raspberry Pi 5), physical
  DualSense over Bluetooth, driven through SDL's HIDAPI driver. Adaptive
  triggers work.

**What happens**

The first in-game vibration (a hit or an explosion) starts rumble on the
client, and it never stops until the session ends. It has also happened with
other clients, so it doesn't look client-specific.

**Log** (`min_log_level = debug`), one session:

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

Turning off "Forward controller rumble".
