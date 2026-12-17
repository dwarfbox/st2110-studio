"""SDP generation and parsing for ST 2110-20/-22 (video), -30 (audio) and -40 (ancillary)."""
import re


def _ts_refclk(ptp):
    """ptp = {'gmid': '08-00-...', 'domain': 127} or None."""
    if ptp and ptp.get("gmid"):
        return f"a=ts-refclk:ptp=IEEE1588-2008:{ptp['gmid']}:{ptp.get('domain', 0)}"
    return "a=ts-refclk:ptp=IEEE1588-2008:traceable"


def _header(sess_id, version, src_ip, name):
    return [
        "v=0",
        f"o=- {sess_id} {version} IN IP4 {src_ip}",
        f"s={name}",
        "t=0 0",
    ]


def build_audio_sdp(*, sess_id, version, src_ip, name, dest_ip, port, channels,
                    encoding="L24", rate=48000, ptime=1, payload=97, ptp=None, ttl=32,
                    channel_order=None):
    lines = _header(sess_id, version, src_ip, name)
    lines += [
        f"m=audio {port} RTP/AVP {payload}",
        f"c=IN IP4 {dest_ip}/{ttl}",
        f"a=source-filter: incl IN IP4 {dest_ip} {src_ip}",
        f"a=rtpmap:{payload} {encoding}/{rate}/{channels}",
    ]
    if channel_order:
        lines.append(f"a=fmtp:{payload} channel-order={channel_order}")
    ptime_s = f"{ptime:g}"
    lines += [
        f"a=ptime:{ptime_s}",
        f"a=maxptime:{ptime_s}",
        _ts_refclk(ptp),
        "a=mediaclk:direct=0",
    ]
    return "\r\n".join(lines) + "\r\n"


def build_anc_sdp(*, sess_id, version, src_ip, name, dest_ip, port, did_sdids,
                  rate_num=25, rate_den=1, payload=100, ptp=None, ttl=32):
    lines = _header(sess_id, version, src_ip, name)
    lines += [
        f"m=video {port} RTP/AVP {payload}",
        f"c=IN IP4 {dest_ip}/{ttl}",
        f"a=source-filter: incl IN IP4 {dest_ip} {src_ip}",
        f"a=rtpmap:{payload} smpte291/90000",
    ]
    fmtp = [f"DID_SDID={{0x{d:02X},0x{s:02X}}}" for d, s in did_sdids]
    rate = f"{rate_num}" if rate_den == 1 else f"{rate_num}/{rate_den}"
    fmtp.append(f"exactframerate={rate}")
    lines += [
        f"a=fmtp:{payload} " + ";".join(fmtp),
        _ts_refclk(ptp),
        "a=mediaclk:direct=0",
    ]
    return "\r\n".join(lines) + "\r\n"


def parse_sdp(text):
    """Parse the first media section of an SDP into a dict.

    Returns {media, port, payload, dest_ip, source_ip, encoding, rate, channels,
             ptime, name, did_sdids, framerate, ts_refclk}.
    """
    res = {"media": None, "port": None, "payload": None, "dest_ip": None, "source_ip": None,
           "encoding": None, "rate": None, "channels": 1, "ptime": None, "name": "",
           "did_sdids": [], "framerate": None, "ts_refclk": None, "origin_ip": None, "fmtp": {}}
    session_c = None
    in_media = False
    for raw in text.replace("\r\n", "\n").split("\n"):
        line = raw.strip()
        if len(line) < 2 or line[1] != "=":
            continue
        t, v = line[0], line[2:]
        if t == "s" and not in_media:
            res["name"] = v
        elif t == "o":
            parts = v.split()
            if len(parts) >= 6:
                res["origin_ip"] = parts[5]
        elif t == "m":
            if in_media:
                break  # only first media section
            in_media = True
            parts = v.split()
            res["media"] = parts[0]
            res["port"] = int(parts[1].split("/")[0])
            res["payload"] = int(parts[3]) if len(parts) > 3 else None
        elif t == "c":
            addr = v.split()[2].split("/")[0]
            if in_media:
                res["dest_ip"] = addr
            else:
                session_c = addr
        elif t == "a":
            if v.startswith("rtpmap:"):
                m = re.match(r"rtpmap:(\d+)\s+([^/]+)/(\d+)(?:/(\d+))?", v)
                if m:
                    res["encoding"] = m.group(2)
                    res["rate"] = int(m.group(3))
                    if m.group(4):
                        res["channels"] = int(m.group(4))
            elif v.startswith("ptime:"):
                try:
                    res["ptime"] = float(v[6:])
                except ValueError:
                    pass
            elif v.startswith("source-filter:"):
                parts = v.split()
                if len(parts) >= 6:
                    res["source_ip"] = parts[5]
            elif v.startswith("fmtp:"):
                body = v.split(None, 1)[1] if " " in v else ""
                for part in body.split(";"):
                    if "=" in part:
                        k, _, val = part.strip().partition("=")
                        if k != "DID_SDID":
                            res["fmtp"][k.strip()] = val.strip()
                for m in re.finditer(r"DID_SDID=\{0x([0-9A-Fa-f]+),\s*0x([0-9A-Fa-f]+)\}", v):
                    res["did_sdids"].append((int(m.group(1), 16), int(m.group(2), 16)))
                m = re.search(r"exactframerate=([\d/]+)", v)
                if m:
                    res["framerate"] = m.group(1)
            elif v.startswith("ts-refclk:"):
                res["ts_refclk"] = v[10:]
    if not res["dest_ip"]:
        res["dest_ip"] = session_c
    if not res["source_ip"]:
        res["source_ip"] = res["origin_ip"]
    return res


def _rate_str(rate):
    """Fraction -> '25' or '30000/1001' (SDP exactframerate)."""
    return f"{rate.numerator}" if rate.denominator == 1 else f"{rate.numerator}/{rate.denominator}"


def build_video_sdp(*, sess_id, version, src_ip, name, dest_ip, port, fmt, codec="raw", payload=96,
                    ptp=None, ttl=32, jxs_bpp=3.0):
    """ST 2110-20 (codec 'raw', RFC 4175) or ST 2110-22 (codec 'jxsv', RFC 9134) video SDP.
    fmt: media.formats.VideoFormat."""
    lines = _header(sess_id, version, src_ip, name)
    lines += [f"m=video {port} RTP/AVP {payload}", f"c=IN IP4 {dest_ip}/{ttl}"]
    common = (f"sampling=YCbCr-4:2:2; width={fmt.width}; height={fmt.height}; "
              f"exactframerate={_rate_str(fmt.rate)}; depth={fmt.depth}; TCS=SDR; colorimetry=BT709")
    if codec == "raw":
        lines += [f"a=source-filter: incl IN IP4 {dest_ip} {src_ip}",
                  f"a=rtpmap:{payload} raw/90000",
                  f"a=fmtp:{payload} {common}; PM=2110GPM; SSN=ST2110-20:2017; TP=2110TPW; "]
    else:
        kbps = int(fmt.width * fmt.height * jxs_bpp * float(fmt.rate) / 1000)
        lines.insert(len(lines) - 1, f"b=AS:{kbps}")
        lines += [f"a=source-filter: incl IN IP4 {dest_ip} {src_ip}",
                  f"a=rtpmap:{payload} jxsv/90000",
                  f"a=fmtp:{payload} packetmode=0; profile=High444.12; level=2k-1; sublevel=Sublev3bpp; "
                  f"{common}; SSN=ST2110-22:2019; TP=2110TPNL; "]
    lines += [_ts_refclk(ptp), "a=mediaclk:direct=0"]
    return "\r\n".join(lines) + "\r\n"
