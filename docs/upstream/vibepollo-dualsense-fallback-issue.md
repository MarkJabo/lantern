# Draft: Vibepollo issue (not submitted yet)

Status: draft for review. Reproduced on Vibepollo 2.23.4 and 2.23.6 (nightly); recheck on the
newest version before filing.

## Title

Automatic DualSense with the USB audio transport installed: if the composite device doesn't enumerate its audio endpoint, no controller is created at all

## Body

**Setup**

- Vibepollo 2.23.4 and 2.23.6 on Windows 11 x64, with the optional **DualSense USB audio
  and haptics** component installed (log: "DualSense USB/audio transport is
  available"). usbip-win2's "USBip 3.X Emulated Host Controller" enabled.
- Gamepad type *Vibepollo Virtual Gamepad (automatic)* (`gamepad = vhf`).
  Every application has **DualSense waveform haptics** off.
- Client: stock Moonlight (moonlight-qt) on Linux with a physical DualSense
  over Bluetooth. No waveform support on the client, so the composite backend
  can't deliver waveform haptics to it anyway.
- Reproduced with a Desktop stream (no Steam involved; HidHide not installed).

**What happens**

On every stream start the composite USB DualSense appears, then is torn down
about five seconds later, and the client's controller doesn't work for the
rest of the session. Steam briefly shows a USB DualSense, then nothing.

Vibepollo log (`min_log_level = debug`):

```
06:53:48.294 Info:  CLIENT CONNECTED
06:53:53.601 Debug: Event timeout: 1B43A43F-62BB-5B96-86C2-D602EAC2CEBB
06:53:53.644 Error: Composite DualSense 0 did not enumerate both HID and a four-channel audio endpoint
06:53:53.644 Error: Gamepad 0 could not create the requested DualSense USB/audio controller
06:54:08.125 Info:  CLIENT DISCONNECTED
```

No "VHF gamepad 0 created" line follows, so the session has no controller.

Devices seen by `pnputil /enum-devices /connected`, polled every 0.3 s:

```
06:53:48.968 + USB\VID_054C&PID_0CE6\...            USB Composite Device
06:53:48.968 + USB\VID_054C&PID_0CE6&MI_00\...      DualSense Wireless Controller (audio)
06:53:48.968 + USB\VID_054C&PID_0CE6&MI_03\...      USB Input Device
06:53:48.968 + HID\VID_054C&PID_0CE6&MI_03\...      HID-compliant game controller
06:53:49.996 + SWD\MMDEVAPI\{0.0.1.00000000}.{...}   Headset Microphone (DualSense Wireless Controller)
06:53:53.678 - all of the above
```

Only the capture endpoint (Headset Microphone) arrived within the wait. The
render endpoint (Speakers, the four-channel one) never did before the
teardown, although Windows has created it for this device on earlier
connections (the first time, about 11 s after the composite arrived). So the
automatic path seems to wait about 5 s, while the per-application option
waits up to 30 s.

**Same result with `gamepad = vhf_ds5`**

Selecting *Vibepollo Virtual Gamepad (DualSense)* explicitly also goes to the
composite backend (as `windows-dualsense-haptics.md` says it does) and fails
the same way. So once the optional component is installed there's no setting
that gives a plain VHF DualSense; the only way back is disabling the USBip
host controller in Device Manager. With it disabled, the same stream gets
"VHF gamepad 0 created as a DualSense controller" and everything works.

**Expected**

The docs say an *explicitly selected* composite controller (`usbip_ds5`, or the
per-application option) does not substitute a VHF or ViGEm controller, which
makes sense. But for automatic selection (and arguably `vhf_ds5`, which names
the VHF driver):

1. If the composite controller can't be created, fall back to the VHF
   DualSense instead of leaving the client without a controller.
2. Use the composite backend only when the client negotiated waveform support
   (`ML_FF_HAPTICS_PCM` / `LI_CCAP_HAPTICS_PCM`); a stock client gains nothing
   from it.
3. Or give `vhf_ds5` its literal meaning (always the VHF DualSense), so users
   can opt out without disabling a device.
4. Consider waiting as long as the per-application path (30 s) for the audio
   endpoint, or logging how long it waited and which endpoint was missing.

**Workaround**

Disable "USBip 3.X Emulated Host Controller" in Device Manager (or don't
install the optional component) and use `gamepad = vhf`.
