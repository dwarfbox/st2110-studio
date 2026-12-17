# Third-party software

ST2110 Studio is MIT-licensed (see [LICENSE](LICENSE)). It contains no code copied from other
projects. It uses the software below, unmodified, either as libraries loaded at run time or as
separate programs. Each keeps its own license.

## Used by the desktop app (installed by you, not bundled)

| Software | License | How it is used |
|---|---|---|
| Qt / PySide6 | LGPL-3.0-only | Python bindings, imported at run time |
| GStreamer (core, base, good, bad), gst-libav | LGPL-2.1-or-later | Media pipelines, loaded through PyGObject |
| PyGObject | LGPL-2.1-or-later | GStreamer bindings |
| python-zeroconf | LGPL-2.1-or-later | mDNS discovery |
| PipeWire | MIT | Separate processes (`pipewire -c ...`, `pw-link`, `pw-dump`) |
| linuxptp (ptp4l) | GPL-2.0-or-later | Separate program, started as a system service |

The LGPL lets these libraries be used from MIT-licensed code. You may replace any of them with
your own (modified) builds: the app only loads them, it doesn't bundle or link them statically.

## Bundled in the Docker image

The image (`ghcr.io/dwarfbox/st2110-studio`) is built on `debian:trixie-slim` and adds Debian's
packages of Python 3, PyGObject, python-zeroconf, GStreamer (base, good, bad, gst-libav), FFmpeg
libraries, linuxptp, ethtool, iproute2 and tini, among others, under their own licenses (GPL-2.0,
GPL-3.0, LGPL-2.1, MIT, BSD, PSF and others).

* Each package's license and copyright notice is in the image at
  `/usr/share/doc/<package>/copyright`. List them with
  `docker run --rm --entrypoint sh ghcr.io/dwarfbox/st2110-studio -c 'ls /usr/share/doc'`.
* The exact package versions are in `/var/lib/dpkg/status`. Their complete corresponding
  source code is available from Debian at <https://sources.debian.org> and
  <https://snapshot.debian.org> (the archive of every version Debian has published), or with
  `apt-get source <package>` on a Debian trixie system.
* The ST2110 Studio code in `/app` is under the MIT License (`/app/LICENSE`).

## Codecs and patents

gst-libav (FFmpeg) decodes formats such as H.264, HEVC and AAC that are covered by patents in some
countries. Licenses for those patents are not part of any software license. Check what applies
where you use or distribute the image.

## Standards

The app implements published specifications: SMPTE ST 2110, ST 2059 and ST 12-2, AES67, IEEE 1588,
IETF RFC 3550, 4175, 8331 and 9134, and AMWA NMOS IS-04, IS-05 and IS-08. Implementing them needs
no license from their authors.
