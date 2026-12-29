# Two-PC LAN SRT Acquisition Guide (Not Yet Live-Tested)

> **Validation Status:** Installed portable FFmpeg `9.1` **does** support `srt` input/output (`--enable-libsrt` verified via `ffmpeg -protocols`). Real two-PC LAN packet transmission is **NOT RUN** in Phase 9 because no second LAN PC was available.

## Preconditions
1. Both PCs share a trusted private RFC1918 LAN (`192.168.x.x` or `10.x.x.x`). Never expose port `9000/udp` to the public internet.
2. Assign a static LAN IP to the CutVera workstation (e.g., `192.168.1.50`).

## CutVera Configuration (`config.toml`)
```toml
[acquisition]
srt_enabled = true
srt_bind_host = "192.168.1.50"  # Wildcard 0.0.0.0 / :: is strictly refused
srt_port = 9000
segment_duration_sec = 300
container_format = "mkv"
```

## Windows Firewall Rule (CutVera Workstation — Private Profile Only)
```powershell
New-NetFirewallRule -DisplayName "CutVera SRT LAN Ingest" -Direction Inbound -Protocol UDP -LocalPort 9000 -Profile Private -RemoteAddress LocalSubnet -Action Allow
```

## Gameplay / OBS PC Settings
- **Output → Output Mode:** Advanced → Recording → Type: **Custom Output (FFmpeg)** (or SRT Stream Output).
- **File path / URL:** `srt://192.168.1.50:9000?mode=caller&transtype=live&pkt_size=1316`
- **Container format:** `mpegts` · **Encoder:** Hardware `h264_nvenc` · **Audio Tracks:** Track 1 (mix), Track 2 (isolated mic).

## Zero-Port Alternative (Recommended First)
If firewall/SRT tuning is unnecessary, enable OBS **Automatic File Splitting (300 s MKV)** on the gameplay PC, share the folder read-only over SMB on the Private LAN, and monitor it via CutVera's **OBS Studio (`two_pc_lan`)** profile.
