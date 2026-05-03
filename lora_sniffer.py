#!/usr/bin/env python3
"""
lora_sniffer.py — DongLoRa packet sniffer
Captures LoRa packets and writes them to an ERF file and/or forwards them
as raw LoRaTap datagrams to a UDP listener (e.g. Wireshark).

Wireshark live-decode tip:
  1. Start Wireshark and capture on the loopback interface.
  2. In Analyze → Decode As, map the UDP destination port to "LoRaTap".
  3. Run:  python lora_sniffer.py --udp 127.0.0.1:5555 --udp-port 5555

ERF file tip:
  Open the .erf file directly in Wireshark (File → Open).
"""

import struct
import time
import socket
import sys
from datetime import datetime
import argparse
import donglora as dl


# ---------------------------------------------------------------------------
# Predefined channel profiles
# ---------------------------------------------------------------------------

PROFILES = {
    "meshcore-nz": dl.LoRaConfig(
        freq_hz=917_375_000,
        sf=7,
        bw=dl.LoRaBandwidth.KHZ_62_5,
        cr=dl.LoRaCodingRate.CR_4_5,
        preamble_len=16,
        sync_word=0x1424,
        tx_power_dbm=20,
        header_mode=dl.LoRaHeaderMode.EXPLICIT,
        payload_crc=True,
        iq_invert=False,
    ),
    "meshcore-au": dl.LoRaConfig(
        freq_hz=915_000_000,
        sf=10,
        bw=dl.LoRaBandwidth.KHZ_125,
        cr=dl.LoRaCodingRate.CR_4_5,
        preamble_len=16,
        sync_word=0x1424,
        tx_power_dbm=20,
        header_mode=dl.LoRaHeaderMode.EXPLICIT,
        payload_crc=True,
        iq_invert=False,
    ),
    "lorawan-eu": dl.LoRaConfig(
        freq_hz=868_100_000,
        sf=7,
        bw=dl.LoRaBandwidth.KHZ_125,
        cr=dl.LoRaCodingRate.CR_4_5,
        preamble_len=8,
        sync_word=0x34,
        tx_power_dbm=14,
        header_mode=dl.LoRaHeaderMode.EXPLICIT,
        payload_crc=True,
        iq_invert=False,
    ),
}

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# ERF
ERF_TYPE_ETHERNET = 0x02

# Fake network layer (Ethernet + IPv4 + UDP wrapper around LoRaTap)
FAKE_MAC_DST  = b'\xaa\xbb\xcc\xdd\xee\xff'
FAKE_MAC_SRC  = b'\x11\x22\x33\x44\x55\x66'
FAKE_IP_SRC   = int.from_bytes(bytes([10, 0, 0, 1]), 'big')
FAKE_IP_DST   = int.from_bytes(bytes([10, 0, 0, 2]), 'big')
LORATAP_PORT  = 4242   # Wireshark: Decode As → LoRaTap on this port

# LoRaTap v0
LT_VERSION_0          = 0
LT_SYNC_WORD_LORAWAN  = 0x34
LT_SYNC_WORD_MESHCORE = 0x12


# ---------------------------------------------------------------------------
# Timestamp helpers
# ---------------------------------------------------------------------------

def erf_timestamp() -> bytes:
    """
    ERF 64-bit timestamp.
    Low  32 bits : binary fractions of a second (little-endian first).
    High 32 bits : seconds since Unix epoch.
    """
    now      = time.time()
    seconds  = int(now)
    fraction = int((now - seconds) * (2 ** 32))
    return struct.pack('<II', fraction, seconds)


# ---------------------------------------------------------------------------
# LoRaTap header builder
# ---------------------------------------------------------------------------

def build_loratap_header(rssi: float, snr: float, freq: int,
                         bw_enum, sf: int) -> bytes:
    """
    Builds a LoRaTap v0 header (15 bytes).

    RSSI encoding (LoRaTap spec):
      SNR >= 0 : pkt_rssi = rssi_dBm + 139
      SNR <  0 : pkt_rssi = (rssi_dBm + 139) / 4

    SNR encoding:
      snr_raw = round(snr_dB * 4)   (two's complement, int8)

    Bandwidth is encoded in 125 kHz steps (0 = <125 kHz, 1 = 125 kHz, …).
    """
    bw_steps = int(bw_enum.khz / 125)              # 62.5 kHz → 0, 125 kHz → 1, …

    rssi_raw = (rssi + 139) if snr >= 0 else (rssi + 139) / 4.0
    rssi_net = max(0, min(254, int(rssi_raw)))

    snr_net  = max(-128, min(127, int(round(snr * 4.0))))

    version_pad     = struct.pack('<BB', LT_VERSION_0, 0)
    header_len      = struct.pack('>H', 15)          # total header length
    metadata        = struct.pack(
        '>IBBBBBbB',
        int(freq),              # Centre frequency (Hz)
        bw_steps,               # Bandwidth (125 kHz steps)
        int(sf),                # Spreading factor
        rssi_net,               # Packet RSSI (encoded)
        0xFF,                   # Max RSSI  (N/A)
        0xFF,                   # Curr RSSI (N/A)
        snr_net,                # SNR (encoded)
        LT_SYNC_WORD_MESHCORE,  # Sync word
    )
    return version_pad + header_len + metadata


# ---------------------------------------------------------------------------
# ERF record builder
# ---------------------------------------------------------------------------

def build_erf_record(encapsulated_payload: bytes) -> bytes:
    """
    Wraps an Ethernet frame in an ERF Type-2 record with 8-byte alignment.

    ERF layout:
      8  bytes : 64-bit timestamp
      1  byte  : type
      1  byte  : flags
      2  bytes : record length  (big-endian, includes header + payload + pad)
      2  bytes : loss counter   (0 = unknown)
      2  bytes : wire length    (big-endian)
      2  bytes : Ethernet pad   (ERF Type 2 requirement)
      N  bytes : payload
      P  bytes : alignment padding (to 8-byte boundary)
    """
    ts          = erf_timestamp()
    wire_len    = len(encapsulated_payload)
    base_len    = 16 + 2 + wire_len                 # header + eth-pad + payload
    pad_len     = (8 - (base_len % 8)) % 8
    rec_len     = base_len + pad_len

    erf_header  = (struct.pack('<8sBB', ts, ERF_TYPE_ETHERNET, 0x00) +
                   struct.pack('>HHH', rec_len, 0x0000, wire_len))

    return erf_header + b'\x00\x00' + encapsulated_payload + b'\x00' * pad_len


# ---------------------------------------------------------------------------
# Fake Ethernet / IPv4 / UDP header builder
# ---------------------------------------------------------------------------

def build_fake_network_headers(payload_length: int) -> bytes:
    """
    Returns a 42-byte fake Ethernet + IPv4 + UDP header.
    This lets ERF files carry LoRaTap inside a standard UDP datagram so
    Wireshark's "Decode As" mechanism can be used to invoke the LoRaTap
    dissector automatically.
    """
    # Ethernet (14 bytes)
    eth = struct.pack('>6s6sH', FAKE_MAC_DST, FAKE_MAC_SRC, 0x0800)

    # IPv4 (20 bytes)
    ip_total = 20 + 8 + payload_length
    ipv4 = struct.pack(
        '>BBHHHBBHII',
        0x45, 0x00,         # Version+IHL, DSCP/ECN
        ip_total,           # Total length
        0x0000, 0x0000,     # ID, Flags+Fragment
        0x40, 17,           # TTL=64, Protocol=UDP
        0x0000,             # Checksum (zero = ignored by most analysers)
        FAKE_IP_SRC,
        FAKE_IP_DST,
    )

    # UDP (8 bytes)
    udp_len = 8 + payload_length
    udp = struct.pack('>HHHH', LORATAP_PORT, LORATAP_PORT, udp_len, 0x0000)

    return eth + ipv4 + udp


# ---------------------------------------------------------------------------
# UDP forwarder
# ---------------------------------------------------------------------------

class UDPForwarder:
    """
    Sends raw LoRaTap datagrams to a remote UDP listener.

    In Wireshark:
      - Capture on the loopback interface.
      - Analyze → Decode As → UDP <port> → LoRaTap
    """

    def __init__(self, host: str, port: int):
        self.dest = (host, port)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        print(f"[UDP] Forwarding LoRaTap datagrams → {host}:{port}")
        print(f"[UDP] In Wireshark: Analyze → Decode As → UDP {port} → LoRaTap\n")

    def send(self, loratap_payload: bytes) -> None:
        """Send a raw LoRaTap frame (header + PHY payload) as a UDP datagram."""
        try:
            self._sock.sendto(loratap_payload, self.dest)
        except OSError as exc:
            print(f"[UDP] Send error: {exc}", file=sys.stderr)

    def close(self) -> None:
        self._sock.close()


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def parse_args():
    parser = argparse.ArgumentParser(
        description="DongLoRa packet sniffer — writes ERF file and/or forwards via UDP.",
        formatter_class=argparse.RawTextHelpFormatter,
        epilog=(
            "Examples:\n"
            "  # Write ERF only (default)\n"
            "  python lora_sniffer.py\n\n"
            "  # Forward live to Wireshark on localhost and write ERF\n"
            "  python lora_sniffer.py --udp 127.0.0.1:5555\n\n"
            "  # UDP only (no file)\n"
            "  python lora_sniffer.py --udp 127.0.0.1:5555 --no-file\n\n"
            "  # Use the LoRaWAN EU profile\n"
            "  python lora_sniffer.py --profile lorawan-eu\n\n"
            "  # Override frequency and SF on top of a profile\n"
            "  python lora_sniffer.py --profile meshcore-au --freq 916500000 --sf 9\n"
        ),
    )

    # I/O
    io = parser.add_argument_group("Output")
    io.add_argument("--out",     default="capture.erf", metavar="FILE",
                    help="ERF output file (default: capture.erf)")
    io.add_argument("--no-file", action="store_true",
                    help="Disable ERF file output (useful with --udp)")
    io.add_argument("--udp",     default=None, metavar="HOST:PORT",
                    help="Forward LoRaTap datagrams to HOST:PORT\n"
                         "(e.g. 127.0.0.1:5555 for local Wireshark)")

    # Radio
    radio = parser.add_argument_group("Radio")
    radio.add_argument("--port",    default="/dev/ttyUSB0", metavar="SERIAL",
                       help="Serial port (default: /dev/ttyUSB0)")
    radio.add_argument("--profile", default="meshcore-nz",
                       choices=list(PROFILES), metavar="PROFILE",
                       help=f"Channel profile: {', '.join(PROFILES)} (default: meshcore-nz)")
    radio.add_argument("--freq",    type=int, default=None, metavar="HZ",
                       help="Override centre frequency in Hz (e.g. 917375000)")
    radio.add_argument("--sf",      type=int, default=None, metavar="N",
                       choices=range(6, 13),
                       help="Override spreading factor (6–12)")

    return parser.parse_args()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    args = parse_args()

    # Validate: at least one output must be active
    if args.no_file and args.udp is None:
        print("[!] Error: --no-file requires --udp (otherwise there is no output).",
              file=sys.stderr)
        sys.exit(1)

    # Build radio config from profile + optional overrides
    config = PROFILES[args.profile]
    if args.freq:
        config = config._replace(freq_hz=args.freq)
    if args.sf:
        config = config._replace(sf=args.sf)

    # Parse optional UDP destination
    udp_fwd = None
    if args.udp:
        try:
            host, port_str = args.udp.rsplit(":", 1)
            udp_fwd = UDPForwarder(host, int(port_str))
        except (ValueError, OSError) as exc:
            print(f"[!] Invalid --udp value '{args.udp}': {exc}", file=sys.stderr)
            sys.exit(1)

    # Summary banner
    print(f"[*] Profile  : {args.profile}")
    print(f"[*] Frequency: {config.freq_hz / 1e6:.3f} MHz")
    print(f"[*] SF / BW  : SF{config.sf} / {config.bw.khz:g} kHz")
    if not args.no_file:
        print(f"[*] ERF file : {args.out}")
    print(f"[*] Serial   : {args.port}")
    print()

    pkt_count = 0

    erf_file = open(args.out, "ab") if not args.no_file else None

    try:
        with dl.connect(args.port, config=config) as dongle:
            print(f"[*] Listening on {dongle.config.freq_hz / 1e6:.3f} MHz  (Ctrl+C to stop)…\n")

            for pkt in dongle.rx():
                now = datetime.now()
                pkt_count += 1

                # Console log
                print(
                    f"[+] #{pkt_count:04d} {now.strftime('%H:%M:%S.%f')[:-3]} "
                    f"{len(pkt.data):3d} B | "
                    f"RSSI {pkt.rssi_dbm:+6.1f} dBm | "
                    f"SNR {pkt.snr_db:+5.1f} dB | "
                    f"{pkt.data.hex()}"
                )

                # Build LoRaTap frame (header + raw PHY payload)
                loratap_hdr     = build_loratap_header(
                                      pkt.rssi_dbm, pkt.snr_db,
                                      config.freq_hz, config.bw, config.sf)
                loratap_payload = loratap_hdr + pkt.data

                # --- UDP forwarding (raw LoRaTap datagram) ---
                if udp_fwd:
                    udp_fwd.send(loratap_payload)

                # --- ERF file (LoRaTap wrapped in fake Eth/IP/UDP) ---
                if erf_file:
                    fake_net   = build_fake_network_headers(len(loratap_payload))
                    full_frame = fake_net + loratap_payload
                    erf_record = build_erf_record(full_frame)
                    erf_file.write(erf_record)
                    erf_file.flush()

    except KeyboardInterrupt:
        pass
    except serial.SerialException as exc:
        print(f"\n[!] Serial error: {exc}", file=sys.stderr)
    finally:
        if erf_file:
            erf_file.close()
        if udp_fwd:
            udp_fwd.close()
        print(f"\n[*] Done — {pkt_count} packet(s) captured.")


if __name__ == "__main__":
    main()
