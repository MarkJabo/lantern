# Draft: Vibepollo issue (ready for review, not submitted yet)

## Title

VHF DualSense: rumble never stops after the first vibration (the stop is deduplicated)

## Body

**Setup**

- Vibepollo 2.23.6 (nightly, commit d5d350a8de8d) on Windows 11 x64. Also
  seen on 2.0.6.
- Gamepad type *Vibepollo Virtual Gamepad (automatic)* (`gamepad = vhf`); the
  log says "VHF gamepad 0 created as a DualSense controller". The optional
  DualSense USB audio and haptics transport is not in use ("DualSense
  USB/audio transport is not installed"), so this is the plain VHF DualSense
  and the ordinary rumble path, not waveform haptics.
- Client: stock Moonlight (moonlight-qt 6.2.0) on Linux (Raspberry Pi 5), physical DualSense over
  Bluetooth through SDL's HIDAPI driver. Adaptive triggers work.
- Game: The Legend of Zelda: Tears of the Kingdom in a Switch emulator, which
  drives the DualSense through SDL. The same values (below) appeared in a
  2.0.6 session with the same game.

**What happens**

The first in-game vibration (a hit or an explosion) starts rumble on the
client, and it never stops until the stream ends.

With the gamepad type set to automatic before the VHF driver was used (a
DualShock 4 through ViGEmBus), it didn't happen.

**Log** (`min_log_level = debug`), one session on 2.23.6:

```
07:05:09.066 Info:  CLIENT CONNECTED
07:05:09.385 Info:  VHF gamepad 0 created as a DualSense controller
07:05:11.329 Debug: VHF feedback poll summary: driver_slot=0 has_rumble_observation=true event_type=5 payload_bytes=32 client_index=0 low=0 high=0 outcome=raise_attempted decoded=1 raise_attempts=1 deduplicated=0 unavailable=0 poll_errors=0 last_poll_error_status=[00000000]
07:05:17.169 Debug: VHF feedback poll summary: driver_slot=0 has_rumble_observation=true event_type=5 payload_bytes=32 client_index=0 low=0 high=0 outcome=deduplicated decoded=5 raise_attempts=0 deduplicated=5 unavailable=0 poll_errors=0 last_poll_error_status=[00000000]
07:05:51.701 Debug: VHF feedback poll summary: driver_slot=0 has_rumble_observation=true event_type=5 payload_bytes=32 client_index=0 low=15360 high=9728 outcome=raise_attempted decoded=2 raise_attempts=1 deduplicated=1 unavailable=0 poll_errors=0 last_poll_error_status=[00000000]
07:06:03.838 Info:  VHF gamepad 0 (a DualSense controller) feedback discarded by the driver this session: none
```

At 07:05:51 the game wrote two feedback reports: one was forwarded (the
nonzero rumble, low=15360 high=9728) and the other was deduplicated. No zero
rumble was forwarded after that, and no further feedback summary appears, so
the client kept rumbling until the session ended 12 seconds later. The
driver discarded nothing.

The same pattern on 2.0.6 (same game, same values):

```
02:31:26 Debug: VHF feedback poll summary: ... low=15360 high=9728 outcome=raise_attempted decoded=6 raise_attempts=1 deduplicated=5 ...
```

**Guess**

2.0.0-beta.3: "Preserved existing PlayStation rumble and trigger feedback when
games sent partial actuator updates." If the game stops rumble with a
DualSense output report that doesn't set the motor-valid flag (or that only
clears the rumble-emulation flag instead of writing zero motors), Vibepollo
may treat the stop as a partial update, keep the old motor values, and then
deduplicate the result. That would explain why it's DualSense-only.

**Expected**

When the game stops rumble, the client receives low=0 high=0.

**Workaround**

Turn off **Forward controller rumble** (`forward_rumble = disabled`): no
rumble, but adaptive triggers keep working. Or give the affected game a
different gamepad type in its application settings, if it doesn't need
DualSense features.
