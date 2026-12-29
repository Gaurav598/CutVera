# OBS Studio Setup Guide (Same-PC & Two-PC LAN)

CutVera supports OBS Studio as an optional, first-class source acquisition adapter using **OBS WebSocket v5** and **finalized recording-directory monitoring** (or optional FFmpeg SRT ingest).

## Recommended OBS Recording Settings (Long Streams, 8h+)

1. **Container:** `Matroska Video (.mkv)` — crash-recoverable if power/OBS fails mid-stream.
2. **Automatic File Splitting:** In **Settings → Output → Recording**, enable **Automatic File Splitting**:
   - Split by **Time**: **`300 seconds` (5 minutes)** (aligns with CutVera default `segment_duration_sec = 300`).
3. **Audio Tracks:** Record **Track 1** as full mix (game + mic) and **Track 2** as isolated creator microphone so CutVera's Stage B audio selector lets you choose cleanly.
4. **Recording Folder:** Choose a dedicated local SSD folder on a volume with ample free space (e.g., `D:\OBSRecordings\`). On a 2-PC LAN setup, share that folder read-only over SMB/LAN or use SRT below.
5. **Encoder:** Prefer hardware `NVENC H.264` (`CBR`/`CQP`) so recording never stalls your CPU/game. CutVera uses stream copy (`-c copy`) when consolidating segments.

## OBS WebSocket v5 Configuration

1. In OBS Studio: **Tools → WebSocket Server Settings**.
2. Check **Enable WebSocket Server** (`port 4455` default).
3. Check **Enable Authentication** and copy the generated password.
4. **Never disable authentication** and never expose port `4455` to the public internet.
5. Supply the password to CutVera via environment variable **`OBS_WEBSOCKET_PASSWORD`** (or paste it into the session-only password field in `/acquire` — CutVera never writes OBS passwords into SQLite).

## Monitoring-Only Safety Default

- CutVera defaults to **`obs_allow_control = false`** (monitoring-only) and **`control_enabled = false`** per profile.
- Even when control is explicitly enabled, CutVera **never** calls `StopStream` — stopping acquisition in CutVera never ends your live YouTube/Twitch broadcast.
- `SplitRecordFile` is detected at runtime and enabled only when `obsWebSocketVersion >= 5.5.0`.

## Two-PC LAN Topology Options

- **Option A (Zero extra listener ports — Recommended):** Share the gameplay PC's OBS recording folder (`two_pc_lan_folder`) and point CutVera's OBS profile `recording_dir` to it while connecting WS v5 to the gameplay PC's private RFC1918 IP (`allow_remote_lan = true`).
- **Option B (Optional SRT — FFmpeg 9.1 verified):** CutVera's portable FFmpeg `9.1` supports `srt`. To enable, set in `config.toml`:
  ```toml
  [acquisition]
  srt_enabled = true
  srt_bind_host = "192.168.x.y"  # Explicit LAN IP (0.0.0.0 is refused)
  srt_port = 9000
  ```
  Configure OBS **Settings → Stream / Output (Custom FFmpeg)** to push MPEG-TS over `srt://<workstation-ip>:9000?mode=caller`.
