# ST2110 Studio

Desktop app (PySide6/Qt) for Linux that sends and receives **SMPTE ST 2110-30 audio** and
**ST 2110-40 ancillary data** over multicast, with **NMOS** (IS-04, IS-05, IS-08, a built-in
registry and controller) and **PTP** control (follow a grandmaster or be one).

No extra Python packages are needed beyond what's installed: PySide6, python-zeroconf,
PipeWire, linuxptp.

## Get it

```bash
git clone https://github.com/dwarfbox/st2110-studio.git
cd st2110-studio
```

Needs: `python-pyside6`, `python-zeroconf`, `pipewire`, `linuxptp` (for PTP).

## Run

```bash
./st2110-studio            # GUI
./st2110-studio --headless # no GUI, NMOS APIs still served
```

To add it to your application menu (KDE etc.), run `./install-desktop.sh` from wherever you
cloned it (`./install-desktop.sh --remove` to undo).

Settings and streams are stored in `~/.config/st2110-studio/config.json`.

### One-time PTP setup (needs sudo)

```bash
sudo bash system/install.sh      # undo: sudo bash system/uninstall.sh
```

This installs the `st2110-ptp4l` service (started/stopped by the app), the
`st2110-ptp-discover` service (lists grandmasters on every domain), a helper that sets the
kernel TAI offset, and a polkit rule so the app can control those services without a password.

## Tabs

| Tab | What it does |
|---|---|
| **Streams** | Add audio senders (1–8 ch, L24/L16, 48 kHz, 1 ms) and ancillary senders (ATC timecode from local time + optional text, 23.98–60 fps). Add receivers and connect them from an SDP, a local sender or the controller. Ancillary receivers have a live monitor (timecode, DID/SDID log). |
| **PTP** | Interface, role (Off / Follower / Auto / Leader), profile (ST 2059-2, AES67, default), domain, priorities. Live port state, grandmaster, offset, path delay. Table of all grandmasters on the network with "Follow selected". |
| **Channel Mapping (IS-08)** | Route any input channel (receivers + local audio input) to any output channel (senders + local audio output). Applied as PipeWire links and kept in place when streams restart. |
| **NMOS Controller** | Lists every sender/receiver in the registry (any vendor), connects/disconnects with IS-05. |
| **Node & Registry** | Node label, HTTP port, built-in registry on/off + priority, which registry to register with, live log. |

## How it works

* **Audio**: one PipeWire driver node clocked from `CLOCK_TAI`, and one small PipeWire process per
  stream (`module-rtp-sink` / `module-rtp-source`). RTP timestamps are TAI × 48 kHz
  (`a=mediaclk:direct=0`), measured within ~0.4 ms. Senders show up as PipeWire outputs and
  receivers as inputs, named after their labels.
* **Ancillary**: RFC 8331 packetization in Python, one packet per frame, 90 kHz TAI timestamps,
  SMPTE ST 12-2 ATC (DID 0x60/0x60, drop-frame aware) and a user text packet (DID 0x51/0x01).
* **PTP**: ptp4l with software timestamping steers the system clock (Follower/Auto); Leader serves the
  NTP-disciplined system clock. Status comes from ptp4l's management socket, and the grandmaster ID
  goes into every SDP's `a=ts-refclk` and the IS-04 node clock.
* **NMOS**: Node API v1.3, Connection API v1.1 (single + bulk; immediate, relative and absolute
  activation), Channel Mapping API v1.0, Registration + Query API v1.3 with WebSocket subscriptions,
  mDNS adverts/discovery (`_nmos-node`, `_nmos-register`, `_nmos-query`). HTTP port 8870 by default.

## Limits

* Software PTP timestamps on this NIC (Realtek r8169): expect microsecond-level accuracy, not the
  sub-microsecond accuracy of hardware timestamping. A NIC with a PTP hardware clock (Intel i210/i225)
  would need ptp4l hardware mode + phc2sys, which isn't wired in yet.
* Audio: 48 kHz only, 1 ms packets (ST 2110-30 Level A/B), up to 8 channels per stream.
* Audio receivers join the multicast group without a source filter (any-source multicast).
* No NMOS security (IS-10/BCP-003, HTTPS). Use on a trusted media network.
* IS-04 v1.3 only.
* Not yet checked against the AMWA NMOS Testing Tool or third-party controllers.
