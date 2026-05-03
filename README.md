# DongLoRa Sniffer

A LoRa packet sniffer that connects to a DongLoRa USB dongle via serial, captures over-the-air packets, and outputs them in two ways:
- **ERF file** (Endace Record Format) — open directly in Wireshark
- **UDP forwarding** — raw LoRaTap datagrams to a live Wireshark capture

This directory also contains a Wireshark Lua dissector plugins for the MeshCore protocol: meshcore_dissector_loratap.lua` (LoRaTap encapsulation).
This is a slightly modified version of the original dissector by Aaron Brown (https://github.com/aaronbrown/meshcore-dissector).

## Running the sniffer

This directory is a Python virtualenv. Activate it first:

```bash
source bin/activate
```

'lora_sniffer.py' can also be run in a non-virtual environment, if the 'donglora' module can be installed.

Basic usage:

```shell script
# Write ERF file (default: capture.erf, default profile: meshcore-nz, default port: /dev/ttyUSB0)
python lora_sniffer.py

# Live decode in Wireshark via UDP
python lora_sniffer.py --udp 127.0.0.1:5555

# Different profile
python lora_sniffer.py --profile meshcore-au

# Override individual radio parameters
python lora_sniffer.py --profile meshcore-au --freq 916500000 --sf 9

# UDP only (no file)
python lora_sniffer.py --udp 127.0.0.1:5555 --no-file
```


Available profiles: `meshcore-nz` (917.375 MHz, SF7, BW62.5), `meshcore-au` (915 MHz, SF10, BW125), `lorawan-eu` (868.1 MHz, SF7, BW125).

## Wireshark setup

**ERF files**: Open `capture.erf` directly in Wireshark. The ERF records wrap LoRaTap inside fake Ethernet/IPv4/UDP (port 4242). In Wireshark, use Analyze → Decode As → UDP 4242 → LoRaTap to invoke the LoRaTap dissector.

**Live UDP**: Capture on the loopback interface in Wireshark. Analyze → Decode As → UDP `<port>` → LoRaTap. Consume the UDP packets on the targe host with `nc -lu <port>` or similar to avoid ICMP port unreachable errors.

**MeshCore dissectors**: Copy `meshcore_dissector.lua` or `meshcore_dissector_loratap.lua` from the parent directory to `~/.local/lib/wireshark/plugins/` to auto-load them.

## Architecture

`lora_sniffer.py` is a single-file script. Data flows as:

```
DongLoRa dongle (serial) → donglora.connect() → RxEvent (data + RSSI + SNR)
  → build_loratap_header()     → LoRaTap v0 header (15 bytes)
  → [UDP path] UDPForwarder.send()   → raw LoRaTap datagram to Wireshark
  → [ERF path] build_fake_network_headers() + build_erf_record()  → .erf file
```


**LoRaTap header** (15 bytes, v0): version, pad, total-length, frequency (Hz, big-endian uint32), BW in 125 kHz steps, SF, RSSI (encoded), max RSSI (0xFF), curr RSSI (0xFF), SNR (encoded, int8), sync word.
- RSSI encoding: `rssi_dBm + 139` when SNR ≥ 0, else `(rssi_dBm + 139) / 4`
- SNR encoding: `round(snr_dB * 4)` as int8
- BW encoding: `int((bw_hz / 1000) / 125)` — 62.5 kHz → 0 (Wireshark LoRaTap dissector does not render BW=0)

**ERF record** (Type 2, Ethernet): 64-bit timestamp (little-endian fraction + seconds), type byte, flags, record length (big-endian), loss counter, wire length, 2-byte Ethernet pad, payload, alignment padding to 8-byte boundary.

**donglora library** (`import donglora as dl`): installed in this virtualenv from `../donglora/lib/python3.12/site-packages/donglora/`. Key API:
- `dl.connect(port, config=config)` — context manager returning a `Dongle`
- `dongle.rx()` — generator yielding `RxEvent` with `.data` (bytes), `.rssi_dbm` (float), `.snr_db` (float)
- `LoRaConfig` is a frozen dataclass; use `config._replace(field=value)` to override individual fields
- `LoRaBandwidth` enum values are wire encoding integers, not kHz — use the `BW_HZ` dict in `sniffer.py` for Hz lookup

# Example output
```commandline
$ source bin/activate
(sniffer) $ python3 lora_sniffer.py --udp 127.0.0.1:5555 --no-file
[UDP] Forwarding LoRaTap datagrams → 127.0.0.1:5555
[UDP] In Wireshark: Analyze → Decode As → UDP 5555 → LoRaTap

[*] Profile  : meshcore-nz
[*] Frequency: 917.375 MHz
[*] SF / BW  : SF7 / 62.5 kHz
[*] Serial   : /dev/ttyUSB0

[*] Listening on 917.375 MHz  (Ctrl+C to stop)…

[+] #0001 10:49:26.251  22 B | RSSI  -11.0 dBm | SNR +12.0 dB | 0200c086b8ad23904e30d219f35a5ba7b04908fcdaa6
[+] #0002 10:49:28.725  96 B | RSSI  -51.0 dBm | SNR +12.0 dB | 150bd6c744c1cac0ab263d2a814147ea5ecfef0f1ecf1b42e352d9e628de1f825993a5ba1a73b573343204c50d98d6703678244bc0052a35f79cf7f3d6d582d1878e815e99fcda27065bcbe0140b3ae43c1a57e015b391d0494fc2b255b1fe92
[+] #0003 10:49:30.752  99 B | RSSI  -51.0 dBm | SNR +12.0 dB | 150ed6c744c1cac0abb45c84f95cb4814147ea5ecf6f0716871b42e352d9e628de1f825993a5ba1a73b573343204c50d98d6703678244bc0052a35f79cf7f3d6d582d1878e815e99fcda27065bcbe0140b3ae43c1a57e015b391d0494fc2b255b1fe92
[+] #0004 10:49:37.564  80 B | RSSI  -51.0 dBm | SNR +12.0 dB | 150bc8d644e6325f87faab74811146ba278b014519aad748eb8651b50e3b9c7c4c82fd8e1648d9df9c777df7ccb5b37df77eed48cf2ff25d71e9384189cd8be184633533b1e17a43db0742b4db540670
[+] #0005 10:49:46.195  76 B | RSSI  -52.0 dBm | SNR +12.0 dB | 1507c8c744c187b48111981283f44194e3f3259386cfdb7e86a4f426be4480f0df31b639a176aa041886cd5adde5ca1f470023c89d83d0aba2932f16e13536cd20e5370dc6d142217a8c5f44
^C
[*] Done — 5 packet(s) captured.
```

# To Do
- Use more modern LoRaTap header format (v1).

```
```
```
