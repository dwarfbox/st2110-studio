# Security policy

## Scope and design assumptions

ST2110 Studio is meant for a trusted, isolated media network, like most ST 2110 equipment:

* The NMOS APIs (IS-04, IS-05, IS-08) and the media server's web UI and API on port 8870 have
  **no authentication or TLS** (no IS-10 / BCP-003). Anyone who can reach the port can read what
  the node advertises and browse the media libraries the server shares. What other machines may
  *change* is limited by the node's remote-control setting (desktop default: stream connections
  only; media server default: everything), see the README's "Access and security".
* Changes from other web sites are refused: requests that change something must come from the
  node's own page or a trusted origin, for a host name of this machine (no DNS rebinding).
* `system/install.sh` installs a polkit rule that lets the installing user start and stop the
  app's PTP services and set the kernel TAI offset **without a password**.
* Senders and receivers use any-source multicast, with no source filtering.

Reports that only restate these points aren't treated as vulnerabilities. Reports that break
them are welcome, for example:

* changing anything from a web page on another origin, or from another machine beyond what its
  remote-control setting allows;
* reading or writing files outside the configured media libraries;
* running commands or code through the APIs, SDP files or media files;
* the polkit rule or helper allowing more than controlling the app's own PTP services;
* crashing or hanging the app with malformed packets, SDP or API requests.

## Reporting a vulnerability

Please report privately through GitHub: on the repository's **Security** tab, choose
**Report a vulnerability**. Don't open a public issue for it. Include the version (commit),
your distribution, and steps to reproduce.

This is a one-person project, so there's no guaranteed response time, but reports are read and
answered as soon as possible.

## Supported versions

Only the latest commit on `main` (and the `latest` Docker image built from it) gets fixes.
