# ST2110 Studio

Desktop app (PySide6/Qt) for Linux that sends and receives **SMPTE ST 2110-20 video** (and
**-22 JPEG XS** where GStreamer has it), **ST 2110-30 audio** and **ST 2110-40 ancillary data**
over multicast, with **NMOS** (IS-04, IS-05, IS-08, a built-in registry and controller) and
**PTP** control (follow a grandmaster or be one).

It also runs as a headless **media server** (Docker image for Unraid): players that stream music
and movies from your shares, which any ST2110 Studio can browse and control.

## Get it

```bash
git clone https://github.com/dwarfbox/st2110-studio.git
cd st2110-studio
```

Needs Python 3.11+, PySide6, python-zeroconf, PipeWire, linuxptp (for PTP) and, for video,
PyGObject with GStreamer.

**Arch**

```bash
sudo pacman -S pyside6 python-zeroconf pipewire linuxptp ethtool \
  python-gobject gst-plugins-base gst-plugins-good gst-plugins-bad gst-libav gst-plugin-pipewire
```

**Debian 13 (trixie) and later**

```bash
sudo apt install python3-pyside6.qtwidgets python3-zeroconf pipewire pipewire-bin linuxptp ethtool \
  python3-gi gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 gstreamer1.0-plugins-base \
  gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-libav gstreamer1.0-pipewire
```

**Ubuntu 24.04, Linux Mint 22** and other releases without a PySide6 package: install the same
list without `python3-pyside6.qtwidgets`, then put PySide6 in a virtual environment inside the
clone. The launcher uses `.venv` automatically when it exists:

```bash
sudo apt install python3-venv python3-zeroconf pipewire pipewire-bin linuxptp ethtool \
  python3-gi gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 gstreamer1.0-plugins-base \
  gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-libav gstreamer1.0-pipewire
python3 -m venv --system-site-packages .venv      # system-site-packages: keeps GStreamer's bindings
.venv/bin/pip install PySide6-Essentials
```

## Run

```bash
./st2110-studio            # GUI
./st2110-studio --headless # no GUI, NMOS APIs still served
./st2110-studio --server   # media server: no PipeWire/GUI, web UI at http://host:8870/ui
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
| **Streams** | Every sender and receiver, with dropped packets (audio streams and video receivers: count, share and current rate) and live network stats for audio streams: RFC 3550 jitter, wander and drift of the arrival time, and transit time against PTP. Add video receivers here (they open a viewer window). Add audio senders (1–8 ch, L24/L16, 48 kHz, 1 ms) and ancillary senders (ATC timecode from local time + optional text, 23.98–60 fps). Add receivers and connect them from an SDP, a local sender or the controller. Ancillary receivers have a live monitor (timecode, DID/SDID log). |
| **Media** | Media sources on this computer or on a media server: test pattern, file player, screen capture (Wayland portal), webcam/capture card. Screen capture sends the computer's sound with it by default; screen and webcam sources can also take the default microphone, or no sound. Each sends ST 2110-20/-22 video and/or -30 audio. Pick a format: its bandwidth is shown against your link speed. Players have a queue, repeat/shuffle, autoplay (when the queue runs out, carry on with the next file in the same folder), and a library browser for the server's shares; **Playing on** shows which player the controls and the library act on. **Watch / listen here** connects this computer's receivers, opens the video and plays the sound on the default output. **Find servers** lists media servers in the NMOS registry. |
| **PTP** | Interface, role (Off / Follower / Auto / Leader), profile (ST 2059-2, AES67, default), domain, priorities. Live port state, grandmaster, offset, path delay. Table of all grandmasters on the network with "Follow selected". |
| **Channel Mapping (IS-08)** | Route any input channel to any output channel, in a node graph (drag between ports) or a list. Inputs: receivers, NMOS-discovered senders, *This computer's sound* (everything playing on the default output, following it when you switch devices), every sound card / USB interface / Bluetooth capture device, and the *monitor* of every playback device (what it is playing). Outputs: senders, NMOS-discovered receivers and every playback device. Applied as PipeWire links and kept in place when streams restart or devices are re-plugged. |
| **NMOS Controller** | Lists every sender/receiver in the registry (any vendor), connects/disconnects with IS-05. |
| **Node & Registry** | Node label, HTTP port, built-in registry on/off + priority, which registry to register with, live log. |

## Media server (Docker / Unraid)

The image runs `--server`: NMOS node + registry, PTP (ptp4l inside the container; Leader by default),
media sources and players, and a web UI on port 8870 (`/ui`). It needs **host networking**
(multicast and PTP don't cross Docker's NAT).

Every folder mounted under `/media` is a library. On Unraid, install it from the template in
[`docker/unraid-template.xml`](docker/unraid-template.xml) (Docker → Add Container → Template URL),
or run it by hand:

```bash
docker run -d --name st2110-media --network host --restart unless-stopped \
  --cap-add SYS_TIME --cap-add NET_ADMIN --cap-add NET_RAW \
  -v /mnt/user/appdata/st2110-media:/config \
  -v /mnt/user/Music:/media/Music:ro -v /mnt/user/Movies:/media/Movies:ro \
  -e NODE_NAME=unraid-media -e PTP_MODE=leader \
  ghcr.io/dwarfbox/st2110-studio:latest
```

`SYS_TIME` lets a PTP *follower* steer the clock (without it, it only measures). The image is built
and smoke-tested by GitHub Actions on every push to `main` (`.github/workflows/docker.yml`).

Clients find the server through the NMOS registry (its node advertises a
`urn:x-st2110studio:media/v1` service), or add its address with **Add server URL…**. Files are
always named as (library, path inside it): clients can't make the server open anything else.

### Video bandwidth

| Format | ST 2110-20 | JPEG XS (3 bpp) |
|---|---|---|
| 320x180p25 8-bit | 24 Mbit/s | 5 Mbit/s |
| 640x360p25 8-bit | 96 Mbit/s | 18 Mbit/s |
| 1280x720p25 10-bit | 482 Mbit/s | 72 Mbit/s |
| 1920x1080p25 10-bit | 1.08 Gbit/s | 163 Mbit/s |
| 1920x1080p50 10-bit | 2.17 Gbit/s | 325 Mbit/s |

Uncompressed HD needs a gigabit link per 1080p25 stream and 10 GbE for 1080p50/60. The app shows
the link speed (`/sys/class/net/*/speed`) next to each choice and warns when a stream won't fit.

## How it works

* **Audio**: one PipeWire driver node clocked from `CLOCK_TAI`, and one small PipeWire process per
  stream (`module-rtp-sink` / `module-rtp-source`). RTP timestamps are TAI × 48 kHz
  (`a=mediaclk:direct=0`), measured within ~0.4 ms. Senders show up as PipeWire outputs and
  receivers as inputs, named after their labels.
* **Ancillary**: RFC 8331 packetization in Python, one packet per frame, 90 kHz TAI timestamps,
  SMPTE ST 12-2 ATC (DID 0x60/0x60, drop-frame aware) and a user text packet (DID 0x51/0x01).
* **Video**: one GStreamer worker process per media source (`python3 -m st2110studio.media.worker`).
  The source (file player, test pattern, screen, webcam) feeds `intervideosink`/`interaudiosink`; a
  separate always-running output pipeline packetizes RFC 4175 (2110-20), RFC 9134 (2110-22) and
  L24/L16 1 ms audio. Players can change tracks, pause and seek while the streams keep running
  (black/silence in between). The output pipeline runs on `CLOCK_REALTIME` with its base time on a
  TAI frame boundary, so RTP timestamps are TAI × 90 kHz / 48 kHz (measured within 0.1 ms audio and
  1.5 ms video of the send time). Senders set the kernel pacing rate (`SO_MAX_PACING_RATE`; needs the
  `fq` qdisc to take effect) and DSCP AF41 (video) / EF (audio). Video receivers decode in a worker and
  hand frames to the GUI through shared memory.
* **PTP**: ptp4l with software timestamping steers the system clock (Follower/Auto); Leader serves the
  NTP-disciplined system clock. Status comes from ptp4l's management socket, and the grandmaster ID
  goes into every SDP's `a=ts-refclk` and the IS-04 node clock.
* **NMOS**: Node API v1.3, Connection API v1.1 (single + bulk; immediate, relative and absolute
  activation), Channel Mapping API v1.0, Registration + Query API v1.3 with WebSocket subscriptions,
  mDNS adverts/discovery (`_nmos-node`, `_nmos-register`, `_nmos-query`). HTTP port 8870 by default.

## Access and security

NMOS has no login here (IS-10/BCP-003 and HTTPS aren't implemented), so the app limits who can
change things instead. Settings live in the desktop app's **Node** tab and the media server's
**Settings → Access**:

* **Other web sites can't change anything.** Requests that change something are refused unless they
  come from the app's own page (same origin) or an origin you list as trusted. Requests for a host
  name that isn't this machine are refused too, which blocks DNS-rebinding tricks. Reading stays open,
  as NMOS tools expect.
* **Remote control** decides what other machines may change:
  * *connect streams (IS-05) only*: the desktop default. NMOS controllers can connect your senders
    and receivers, but not reroute your audio channels (IS-08), touch media sources or change settings.
  * *everything*: the media server's default, so its web UI works from other machines.
  * *nothing*.

  This machine itself can always change everything, and other nodes can always register with the
  built-in registry.
* **Answer on**: every network interface, or only the media interface (not Wi-Fi, a VPN or a
  docker bridge).
* The media server only accepts library folders inside its media mount (`/media` in the container).
* Locked the server's web UI out? Set `REMOTE_CONTROL=all` on the container and restart it.

Still: run it on a network you trust. Anyone who can reach it can read what it advertises and
watch or listen to its streams, which is how ST 2110 multicast works. The PTP setup also lets your
user control the PTP services without a password.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Limits

This is beta software. It has been tested on Arch Linux and in the Debian-based Docker image,
mostly between copies of itself.

* PTP uses software timestamping: expect accuracy of tens of microseconds, not the
  sub-microsecond accuracy of hardware timestamping. The interface must support software transmit
  timestamps (`ethtool -T`); many Wi-Fi drivers don't, and the app refuses to start PTP on them.
  Multicast over Wi-Fi also loses packets in bursts: use wired Ethernet for streams. A NIC with a PTP hardware clock (Intel i210/i225)
  would need ptp4l hardware mode + phc2sys, which isn't wired in yet.
* Video: progressive 4:2:2 only (8/10-bit), BT.709 SDR. Packets are paced evenly at about 1.4x the
  stream's average rate (streams up to 300 Mbit/s), not to the ST 2110-21 narrow model: fine for
  software receivers, maybe not for strict hardware ones.
  JPEG XS needs GStreamer's SVT-JPEG-XS elements, which Arch and Debian don't ship yet; the app
  shows it as unavailable until they're installed.
* Screen capture and webcam sources haven't been tested much on real hardware yet. Screen capture
  needs you to pick a screen in the portal dialog.
* Without real-time scheduling, audio can glitch under load. Distributions that grant it through
  the `pipewire` group (Debian, Ubuntu, Mint) need `sudo usermod -aG pipewire $USER` and a new
  login.
* Audio: 48 kHz only, 1 ms packets (ST 2110-30 Level A/B), up to 8 channels per stream.
* Audio receivers join the multicast group without a source filter (any-source multicast).
* IS-04 v1.3 only.
* Not yet checked against the AMWA NMOS Testing Tool, third-party controllers or hardware devices.
* No automated test suite yet.

## License

MIT, see [LICENSE](LICENSE). Third-party software, the Docker image's contents and where to get
their source code are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
