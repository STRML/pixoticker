# Pixoticker

Firmware and a small relay server for a 128×64 HUB75 LED panel driven by an
ESP32 (no PSRAM, 4 MB flash). The panel draws whatever frames a remote relay
hands it. It dials out for everything: one TLS connection for ops and
telemetry, and UDP for frames. It needs no inbound ports, no port forwarding
and no laptop left running on the same network.

The display is a 128×64 panel built from two 64×64 modules side by side
(1/32 scan, FM6126A drivers). The module layout is a runtime setting, so other
HUB75 layouts of up to four modules work too.

```
renderer ──POST /frame──▶ relay ══UDP strips══▶ ESP32 ──HUB75──▶ panel
   ▲                       │  ◀──UDP hello───
   │                       └───TLS stream───▶   (ops, keepalives)
   └────── /op, /device ───┘   (brightness, OTA, telemetry)
```

## What is here

```
src/                firmware (Arduino, ESP32)
  main.cpp          boot, HTTP API, relay pull loop, OTA, Wi-Fi setup page
  panel.cpp/.h      HUB75 setup, drawing, panel configuration
  relay_ca.h        ISRG Root X1, pinned so the relay chain verifies
  pxt_rules.h       pure decisions (UDP or stream, OTA image already here), host-tested
  secrets.h.example  copy to secrets.h: relay host, port, key
server/
  pxtrelay.py       relay: frame store, stream, ops, firmware hosting
  test_relay.py     loopback checks for the relay (python3 server/test_relay.py)
tools/
  onboard.sh        build, flash over the air, verify frames arrive
  publish_fw.sh     ship a firmware image to the panel through the relay
  flash.sh          POST a firmware image to a panel
  flash_serial.py   serial flash and full flash dump, for recovery
  mon.py            capture the boot log over serial
  render.py         draw a chart or text and push it as a frame
  pull.py           long-poll the relay and repaint a local network panel
  pixels_demo.py    colour and geometry checks
  mirror.js         mirror a browser canvas of any website onto the panel
  serial_cmd.py     serial helpers
  serial_port.py    shared by the serial tools: PlatformIO's Python, the one adapter
  test_serial_port.py  checks for serial_port.py (python3 tools/test_serial_port.py)
  orderbook.js      example: live Deribit BTC-PERPETUAL depth (bun)
  ccusage.py        example: Claude Code spend from ccusage, daily bars
  screen.py         layout helper: chart band over five lines of text
  font46.py         4x6 pixel font (X11 Misc-Fixed, public domain)
  bdf2font.py       turn a BDF font into a table like font46.py
  test_publish_fw.py  loopback checks for publish_fw.sh (no hardware needed)
  test_rules.cpp    host checks for src/pxt_rules.h:
                    c++ -std=c++17 -Isrc tools/test_rules.cpp -o /tmp/t && /tmp/t
board/              cluster status board: node agents post GPU, memory and token rates
  agent.py          per-Mac agent (stdlib, Python 3.9): ioreg GPU %, vm_stat memory %, mlx-serve rates
  board.py          ingest, layout rotation, LED-style preview gallery, pushes frames to the relay
  ha_dim.py         optional Home Assistant WebSocket night-mode dimmer driven by room lights
  layouts.py        five 128x64 layouts for four nodes: rows cols quad spark focus
  preview.py        contact sheet of every layout against fixture clusters
  Dockerfile        one image for the relay and the board
  test_board.py     loopback checks (python3 board/test_board.py)
  test_ha_dim.py    unit checks for HA night-mode dimming (python3 board/test_ha_dim.py)
```

The examples push straight to the panel and send `PXT_RELAY_KEY` as
`X-Api-Key`; `ccusage.py --relay URL` goes through the relay instead.

```sh
export PXT_RELAY_KEY=...
bun tools/orderbook.js 192.168.4.1          # 8 fps by default
tools/ccusage.py 192.168.4.1 --watch 300    # needs ccusage on PATH
tools/screen.py --out preview.png           # needs pillow
```

## Cluster board

`board/` shows up to four Macs running [mlx-serve](https://github.com/ddalcu/mlx-serve): GPU %,
memory %, and decode and prefill tokens per second.

```
agent.py (each Mac) ──POST /ingest──▶ board.py ──POST /frame──▶ relay ──▶ panel
                                         └── GET /  every layout, live, as LED dots
```

Each agent reads its box's `/metrics.json` once a second and posts one small JSON document with
`X-Api-Key`. Live rates are the counter growth over 8 s, because the server's counters move in lumps
(a prefill chunk, a round of drafted tokens). A busy node shows its live rate; an idle one shows the
last request's average, dimmed, until it is 30 s old (`LAST_S`), then `0`; a busy node whose prefill or decode has stopped shows a dimmed `0` too, in the metric's own colour (grey at the night-dimming level is nearly black on the panel). `--` means no data. The agent reports each average with its age (`dec_last_age`, `pre_last_age`), so the clocks of the Studios and the board need not agree, and an average with no age is not shown (an agent older than this change shows `0` there until it is updated). A node that stops reporting for 10 s turns grey with `STALE`, so a dead
agent never leaves old numbers on the panel. A node that never reported shows `--`.

**Metrics source.** `--metrics URL` is where the agent reads. The default is the local server's
`http://127.0.0.1:11234/metrics.json`. Behind the DS41 router, give each Studio the router's per-studio URL, for
example `http://127.0.0.1:11234/metrics.json?node=studio1`: the router answers `200` with that box's server, `404
{"error": "worker"}` for a tensor-parallel worker (silent here, since the agent finds its leader through `ps`), `404
{"error": "unknown node"}` or `503` otherwise. The agent logs any other error status as `metrics refused: HTTP 503
from <url>`, once a minute per status. A bare `/metrics.json` on the router is answered by a different group on each
read, and one that refuses makes the panel flip between figures and `--`.

**On a Studio.** The agent runs from `~/opt/pixoticker/agent.py` under the launchd agent `local.pixostat`
(`~/Library/LaunchAgents/local.pixostat.plist`) and logs to `~/.mlx-serve/logs/pixostat.log`. The Studios run
the stock Python 3.9, so `agent.py` stays standard-library only. `launchctl kickstart -k` restarts the process but
does not re-read an edited plist; after changing its arguments, run `launchctl bootout gui/$UID/local.pixostat`
and then `launchctl bootstrap gui/$UID ~/Library/LaunchAgents/local.pixostat.plist`.

**Night dimming.** Set `--dim "20:00-07:30@0.25"` (`BOARD_DIM`, with `--tz` or `BOARD_TZ`) and the board dims every
frame it sends inside that window. The board does this because firmware brightness ops are not replayed after a
reconnect. Each pixel scales by its brightest channel, so its hue survives. Plain scaling takes a grey label from
95 to 24, which the LEDs barely show, so a content pixel (brightest channel 50 or more) never goes below a floor of
40; `@0.25:55` sets another floor. Above the floor, brightness still climbs at half the dim level (at least 0.025
a level, so two colours 40 apart stay a whole step apart at any setting), so a live colour stays brighter than its
idle variant. A pixel never gets brighter than it was, and anything under 50 (bar tracks,
rules) fades as usual.

For room-aware dimming instead of a fixed clock window, pass `--ha-url` (`BOARD_HA_URL`), `--ha-token-file`
(`BOARD_HA_TOKEN_FILE`), and `--ha-lights` (`BOARD_HA_LIGHTS`, either `area:<id>` or a comma-separated list of light
entity IDs). `board/ha_dim.py` subscribes to Home Assistant's WebSocket `render_template` stream and dims whenever
all watched lights are off (add `--ha-sun sun.sun` / `BOARD_HA_SUN=sun.sun` to restrict dimming to after sunset).
`BOARD_DIM` still sets the dim level and floor (`@0.25` or `@0.25:55`), or a full `HH:MM-HH:MM@level` fallback
schedule used if Home Assistant is unreachable for more than 60 s.

**Range bars.** The focus view draws a bar under the decode and prefill numbers: the live rate as a fraction of
that node's usual peak, so 40 tok/s against a 200 tok/s peak reads as 20%. The board learns the peak by watching
(`board/peaks.py`): the highest value that held for three samples in a row (a one-sample spike cannot set the
scale), decaying with a three-day half-life so it follows a node that got slower. It is kept per node and per
number of nodes sharing the job, because four Studios in tensor parallel decode at a different rate from one
alone, and per metric. Until 60 such samples have been seen the bars use a default scale (150 tok/s decode,
3000 tok/s prefill). `--state-file` (env `BOARD_STATE_FILE`) saves the peaks every minute, so a restart keeps them.

**Machine stats.** The agent also reports the machine's GPU temperature, power and CPU load, and the layouts draw them
where there is room. Every number on the panel is in its metric's colour. A percentage is a letter, two digits and a
`%` (`G93%` GPU, `M82%` memory, `C12%` CPU; a single digit pads to `C08%` so the figure never jumps, and nothing shows above `99%`). Memory turns red above `M90%`. A rate is a letter and
a figure (`D118` decode, `P2.4K` prefill). The machine's own units go after the figure: `58C` temperature, `209W` watts.
The loads sit together in the order GPU, CPU, memory (`G93% C12% M82%`) and the hardware pair after the tag or beside
the bars (`58C 209W`).

`focus`, `spark`, `cols` and `quad` open with a cluster bar, with no label because the whole cluster is implied:
`G64% C31% M64% 836W D217 P3.2K` is the average GPU, CPU and memory percent of the nodes that are reporting, the
summed watts (`1.2KW` from a thousand, capped at `9.9KW`), and the summed decode and prefill rates. A tensor-parallel
job counts once in the rates, and every machine counts in the averages. `rows` is full and has no bar.

| Figure | Source (no sudo) | Shown |
|---|---|---|
| `temp`, GPU degrees C | `~/.local/bin/latch sensors` every 10 s (about 0.4 s of one core; a failed read keeps the last figure for a minute) | `rows` right of the bars and `quad` after the tag, as `58C`. White below 70, amber from 70, red from 85 |
| `watts`, whole machine | the SMC key `PD0R` through IOKit and `ctypes`, every second (`PSTR` reads 0 on a Studio) | `rows` right of the bars, `spark` in the column after the history, `quad` after the tag, as `209W`, and summed in the cluster bar. Capped at `999W` a node for width |
| `cpu`, busy percent | the kernel's `host_statistics` tick counters between two reads | between GPU and memory, as `C12%`: `rows` in the number row, `quad` and `focus` in the row of loads; `spark` keeps it under the watts; averaged in the cluster bar. Every figure sits right-aligned in a fixed five-character slot, so one gaining a digit moves nothing beside it |

To make room the `rows` and `focus` GPU and memory bars are shorter, the `spark` history is 36 samples (it was 62) and
its cluster history sparkline is gone, `quad` no longer prints `TOK/S` (a small `D` follows the big decode figure and
`P` labels prefill beside it) and trades its two 1 px bars under the numbers for two 1 px columns on the quadrant's
left edge, and `focus` leads its decode label with the node's tag and draws no temperature or watts of its own. A
figure outside its range (temperature 10 to 130, watts above 1000, CPU outside 0 to 100) is dropped, a node that is not
reporting shows none, and without Latch or readable SMC the agent just reports less.

**Tensor parallel.** Only rank 0 runs an HTTP server, so only it has token counters; the other ranks run
`mlx-serve worker ... --coordinator 10.254.<ab>.<n>:<port>` and would show idle while their GPUs work. An agent
that finds such a process (and has no server of its own) reports `worker: true` and `follows: studio<n>` (the last octet of rank 0's cable
address is rank 0's Studio number). The board then shows rank 0's live rates, last averages and state on each
worker, since every rank decodes every token, and leaves the workers out of the summed rates so a token counts
once. A worker whose coordinator is off the mesh follows the busiest node that is not a worker. A worker never
follows a worker, and one whose leader has gone stale shows its own numbers.

```sh
python3 board/preview.py --out sheet.png                       # every layout x busy, prefill, degraded
python3 board/board.py --port 18101 --ingest-key-file ~/.pxt_ingest_key   # gallery on :18101
python3 board/agent.py --name studio1 --board http://board-host:18101      # on each Mac
curl -H "X-Api-Key: $(cat ~/.pxt_ingest_key)" -d '{"layout":"rows"}' http://board-host:18101/layout   # or "auto"
```

`BOARD_NODES` names the slots (default `studio1,studio2,studio3,studio4`), `BOARD_RELAY_URL` and
`BOARD_RELAY_KEY_FILE` send frames to the relay, and `BOARD_LAYOUT` pins a layout (default `auto`,
15 s each). The same image runs the relay: `python server/pxtrelay.py --bind 0.0.0.0`.

## Quick start

1. Flash the firmware over USB the first time:

   ```sh
   cp src/secrets.h.example src/secrets.h   # fill in relay host and key
   pio run -e esp32dev -t upload
   ```

2. The panel brings up a Wi-Fi access point named `PixoTicker`. Join it, open
   `http://192.168.4.1/`, and give it your network. It reconnects itself from
   then on and keeps the access point up for recovery.

3. Run the relay on any host with a public HTTPS name:

   ```sh
   echo "a-long-random-string" > ~/.pxt_relay_key
   python3 server/pxtrelay.py --port 18100        # binds 127.0.0.1
   ```

   Frames go out on UDP port 18102 (`--udp-port`, 0 turns it off). That port
   must reach the relay from the internet, so bind it with `--bind 0.0.0.0` or
   forward it, and open it in the firewall. Without it the panel keeps frames
   on the TLS stream. With `--udp-port 0` the relay offers no UDP at all.

   Put it behind nginx with a Let's Encrypt certificate:

   ```nginx
   location /pxt/ {
       proxy_pass http://127.0.0.1:18100/;
       proxy_http_version 1.1;
       proxy_set_header Connection "";
       proxy_buffering off;
       proxy_read_timeout 3600s;
   }
   ```

4. Push a frame. Straight to the panel while you are on its access point:

   ```sh
   PXT_RELAY_KEY=... tools/render.py 192.168.4.1 --watch 60
   ```

   Through the relay, from anywhere (a 128x64 RGB565 file is 16384 bytes):

   ```sh
   curl -H "X-Api-Key: $PXT_RELAY_KEY" --data-binary @frame.565 https://relay.example.com/pxt/frame
   ```

## Configuration

The relay host, port and key are compile-time settings in `src/secrets.h`
(gitignored) or build flags:

```
-DPXT_RELAY_HOST=\"relay.example.com\" -DPXT_RELAY_PORT=443 -DPXT_RELAY_KEY=\"...\"
-DPXT_RELAY_UDP_PORT=18102
```

With no host the firmware still runs: it serves its access point and its HTTP
API, and simply never dials out.

The relay reads its key from `--key-file` (default `~/.pxt_relay_key`), binds
loopback by default so nginx terminates TLS, and serves nothing to a client
without the key.

## Shipping firmware

> **On a lossy link this download fails.** It installed two images on 2026-11-09, at night. On
> 2026-11-14, by day, a dozen tries died after 4 to 49 KB, and the resume never reached the relay
> (`/device` `ota` read `http -1 8192/1160544`; nginx logged no `Range` request). The cause is the
> panel's own LEDs, under Known limits. Night dimming, or the LAN upload below, gets an image across.

The panel has no inbound port, so firmware reaches it the same way frames do.
Set four variables and run `tools/publish_fw.sh`:

```sh
export PXT_RELAY_URL=https://relay.example.com/pxt   # relay base URL
export PXT_RELAY_SSH=relay-host                      # ssh name of the relay host
export PXT_RELAY_HOST=relay.example.com              # built into the image
export PXT_RELAY_KEY=...                             # built into the image
export PXT_RELAY_FW=firmware/pxt.bin                 # optional: where the relay reads the image on that host
tools/publish_fw.sh
```

The script:

1. Rebuilds the image with the relay host and key, and refuses an image that
   doesn't contain the key.
2. Copies it to `~/firmware/pxt.bin` on the relay host (`PXT_RELAY_FW` changes the path, and
   the relay's `--firmware` flag must name the same file) and checks the SHA-256 the relay serves
   from `/fw`.
3. Queues `{"type":"ota","path":"/pxt/fw","size":N,"sha256":"..."}`.
4. Re-queues the op every 10 s for up to three minutes, until the panel
   reports a restart (a new build, or uptime going backwards) and the restarted
   panel has a frame: one the relay streamed to it, or, on UDP, one the panel
   reports it showed whole.
5. Watches the new build for 60 s (`PXT_SETTLE`). A build that crashes drawing
   its first frames is rolled back by the bootloader, so the script exits 0
   only if the same build is still up and has not restarted. A rollback or a
   restart exits 3, and a `/device` it cannot read exits 2.

The panel closes its stream before it downloads, since a second TLS session
doesn't fit beside the first. It installs only when the size and SHA-256 match,
and it ignores an op for an image already on it, so a re-queued op never
reinstalls. It keeps no record of what it installed: it hashes the image in
the running partition and the one set to boot next, straight from flash. Each
hash covers the partition up to the image's length, which with the digest the
build appends is exactly `firmware.bin`, so it matches the op's `sha256`. A
rollback, a `/u` install or a power cut cannot leave the answer out of date.
The first op after a boot hashes both images once, after the stream closes
(about a second, estimated); later ops use the cached hashes. If either
hash cannot be read, the panel installs nothing and waits for the next op.

### Over the LAN

When the relay download keeps failing, post the image to the panel's own `/u` from any machine that
reaches its address. Darken the LEDs and stop the board first, so the panel is not jamming its own
receiver or decoding frames while the image arrives:

```sh
curl -H "X-Api-Key: $PXT_RELAY_KEY" -d level=0 http://PANEL/brightness
ssh nas 'sudo docker stop pxt-board'
curl -H 'Expect:' -H "X-Api-Key: $PXT_RELAY_KEY" \
  -F 'update=@.pio/build/esp32dev/firmware.bin;type=application/octet-stream' http://PANEL/u
ssh nas 'sudo docker start pxt-board'
curl -H "X-Api-Key: $PXT_RELAY_KEY" -d level=128 http://PANEL/brightness
```

Retry the upload until it answers `update ok, rebooting`; on 2026-11-14 one try in three got through.
Brightness is saved, so the new image starts dark until the last line. Do not upload from `/safe`:
the safe flag is saved too, the new image boots without its panel, never draws the frame that
confirms it, and the reboot that clears the flag rolls it back.

## Panel API

Served on the panel's own address (`192.168.4.1` on its access point). Every route
that changes the device needs the relay key in an `X-Api-Key` header (the Wi-Fi
setup form takes it as a field). A build with no key configured leaves the API
open, which suits the bench and nothing else.

| Route | Method | Purpose |
|---|---|---|
| `/state` | GET | heap, pull counters, TLS mode, panel config (fields below) |
| `/frame` | GET/POST | read the frame as raw RGB565, or post it base64 encoded (RGB565 or RGB888) |
| `/pixel`, `/pixels` | POST | set one or many pixels |
| `/brightness` | POST | 0–255 |
| `/panel` | POST | module layout: `across`, `down`, `serp`, `invclk`, `modh`; saves and reboots |
| `/panel/try` | POST | apply a layout now under the boot watchdog; saved if the panel starts |
| `/boots` | POST | reset the boot counter |
| `/test` | GET | ruler: border, corner markers, 16 px ticks |
| `/u` | POST | firmware upload |
| `/update` | GET | upload page |
| `/safe` | POST | boot into safe mode (no panel init) |
| `/reboot` | POST | restart |

The memory fields in `/state` say whether a TLS handshake has room. The relay's
`/device` repeats them from `X-Pxt-State`, as of the last stream connect.

| Field | Meaning |
|---|---|
| `heap` | free heap now |
| `maxblock` | largest free block now; a handshake needs one big contiguous block |
| `minheap` | lowest free heap since boot. A handshake that failed with an allocation error shows here as a low mark |
| `reset` | why the previous boot ended: `poweron`, `sw` (asked for), `panic`, `task_wdt`, `int_wdt` (the app's watchdogs), `brownout`, or `wdt`: the RTC watchdog, which runs only while the bootloader does, so the boot hung before the app started (seen after a slow power-up) |
| `udp_stack` | bytes of the UDP task's stack never used, as it last measured; 0 until UDP starts |
| `hsheap`, `hsblock` | free heap and largest block as the last TLS handshake began, with the UDP task stopped. The handshake needs room from here; compare with `minheap` |
| `boots` | failed boots in a row (crashes, watchdogs, the panel guard); at 2 the panel boots safe |

Frames are 128×64 RGB565, big-endian. The panel is wired with green and blue
swapped, so a client that packs RGB565 itself has to swap them too:

```
((r & 0xF8) << 8) | ((b & 0xFC) << 3) | (g >> 3)
```

`/pixel`, `/pixels`, RGB888 frames and the relay's `fmt=888` do the swap for
you. Frame bodies posted to the panel are base64 because its web server keeps a
plain body in a NUL-terminated string, where the first 0x00 byte would cut the
frame short. The relay's `POST /frame` takes raw bytes. Firmware uploads to
`/u` need `Expect:` turned off (`curl -H 'Expect:'`), or the server answers
before the body arrives.

## Mirror a browser canvas

`tools/mirror.js` streams any same-origin `<canvas>` to the panel, so a
browser game or chart becomes the display. Set the panel address, then paste
the script into the page console or inject it over the DevTools protocol:

```js
window.__PXT_HOST = "192.168.4.1";
window.__PXT_KEY = "...";           // only if the build has a key
// paste tools/mirror.js here
window.__mirror.running = false;    // stop
```

The script letterboxes the canvas into 128×64, skips identical frames, and sends
at most about 11 frames a second. WebGL canvases clear their drawing buffer
after each composite, so a capture from a timer reads an empty buffer about
half the time and the panel flickers. The script wraps `requestAnimationFrame`
and captures right after the page's own draw callback instead. Uploads use
`mode: "cors"`; the panel answers the preflight for `X-Api-Key`.

## Relay protocol

Frames travel by UDP. Ops and telemetry travel on one long-lived TLS stream.

A TCP stream queues frames. When the panel's Wi-Fi slows, every proxy between
the relay and the panel buffers what the relay already wrote, and the panel
plays it back minutes late. The relay's 32 KB `SO_SNDBUF` only slows the relay
when its own socket faces the panel. Behind nginx or a Docker port the relay
writes to a local proxy that never pushes back. UDP has no queue to fill: a
datagram the link cannot carry is dropped, and the next frame replaces it.

### UDP frames

```
panel ──PXTH hello every 4 s──▶ relay      from a fixed local port, opens the NAT path
panel ◀──PXTS strip × 16─────── relay      on every new frame, and the current frame on each hello
panel ◀──PXTA ack────────────── relay      a hello before the relay holds any frame
```

| Datagram | Bytes |
|---|---|
| `PXTH` hello | magic, hello nonce (8 random bytes), stream token (8), then u32 each: boot nonce, hello counter, newest seq shown, whole frames shown. MAC |
| `PXTS` strip | magic, seq, boot nonce (u32 each), hello nonce (8), index, count, first row, rows, enc (0 raw, 1 runs), pixels, MAC |
| `PXTA` ack | magic, relay seq, boot nonce (u32 each), hello nonce (8), MAC |

The MAC is the first 16 bytes of HMAC-SHA256 under the relay key, over the
rest of the datagram. Integers are big-endian.

- A frame is 16 strips of 4 rows. Each strip decodes on its own, so a lost
  datagram costs 4 rows of one frame. A strip is at most 1065 bytes.
- Each strip is run encoded (hi, lo, count) when that is smaller. A typical
  board frame is 5.6 KB run encoded against 16 KB raw.
- The relay always sends its newest frame. Frames posted while it sends are
  skipped, never queued.
- Each frame's strips start at a different index, so a panel whose UDP queue
  drops the end of each burst still gets every row over a few frames.
- The panel drops a strip with a bad MAC, and a strip older than the newest
  seq it holds. It shows a frame once all its strips arrive, or 250 ms after
  the first strip of a frame it has not shown, so lost strips never freeze it.
- Every hello carries a fresh random nonce. Every datagram the relay sends
  back names the panel's boot and echoes the nonce of its latest hello.
- The panel keeps the nonces of its last four hellos in RAM and drops any
  datagram that does not echo one sent in the last 10 s, timed by its uptime
  counter. A reply that arrives after the next hello still counts. A captured
  datagram replayed later, or after a reboot, does not draw, and cannot keep a
  dead link looking alive.
- Each control stream connect gets a fresh random token in the `X-Pxt-Udp`
  response header. The relay takes a hello only with the current token, from
  the boot that opened that stream, and only when its counter is above the
  last one under that token. TLS cannot be replayed, so a hello captured under
  an earlier stream, boot or relay run gets nothing, and so does one replayed
  from any address. The panel sends no hello until it holds a token.
- No wall clock feeds any of these checks, so a clock step cannot reopen a
  replay window.
- The relay forgets the panel's address after 20 s without a hello.
- The seq counter starts from the clock when the relay starts. A hello names
  the newest seq the panel has shown, and the relay moves its counter past it,
  so a restarted relay is never stuck below the panel.

**Frames are signed, not encrypted.** Anyone on the path can see what the panel
shows. Nobody without the key can change it. Ops and the key never travel by UDP.

### TLS stream

In UDP mode the panel asks for `GET /stream?enc=rle&frames=0`. With `frames=0` the stream
carries ops and a keepalive every 15 s, and no frames. Each chunk starts with
a four-byte magic:

```
PXTO + n + json              one op: brightness, ota, reboot
PXTF + seq + 16384 bytes     raw frame, 128×64 RGB565 (no frames=0 only)
PXTR + seq + runs            the same frame, run encoded (enc=rle, no frames=0 only)
```

- A new stream gets only the ops posted after it connected. Replaying a queued
  `reboot` on every reconnect would restart the panel forever.
- Each op travels in its own chunk, capped at 180 bytes, because the firmware's
  op buffer is small.
- When a client sends a `since` above the relay's counter (a cursor from
  before a relay restart), the relay treats it as zero.
- The panel reconnects after 45 s without a byte.

**Start on TCP, upgrade to UDP.** The panel always starts with frames on the
stream, as old firmware does. It says hello on UDP once a 200 gives it a
token. After 30 s of valid datagrams it reconnects with `frames=0`. It drops
back to frames on the stream the moment its last 200 carried no token (a relay
without UDP, or a proxy that strips the header) or no valid datagram has come
for 10 s (UDP blocked, relay restarted). A reconnect while UDP is live stays
on UDP. The rule: the panel never asks for a frame-free stream without a token
and a valid datagram in the last 10 s, so it is never dark for longer than
that. Old firmware never sends the
flag and gets frames on the stream as before, at most 4 a second
(`STREAM_FPS`).

Relay routes: `POST /frame`, `GET /stream?since=N&enc=rle&frames=0`, `GET /next`,
`GET /raw`, `GET /latest`, `POST /op`, `GET`/`POST /device`, `GET /fw`, `GET /health`.

Frames are written straight into the display buffer as they arrive.
`panel_show` copies into the DMA buffer and flips, so updates are tear free.

## Recovery

The panel never trusts the image it just booted blindly. On first boot after an
update it waits for one complete frame; if none arrives it resets into the
previous image. A boot counter plus a one-shot timer catches a panel
configuration that hangs boot, and `/safe` (or two failed boots in a row) boots
with the panel disabled so the HTTP API stays reachable. A boot counts as failed
when it ended in a crash, the app's interrupt or task watchdog, a brownout or
the panel guard's restart, judged by the reset reason the next boot reads. Power on, the EN pin (every
serial tool pulses it) and restarts the firmware asks for do not count. The
count starts over once a boot stays up for 60 s.

**Dump your own stock firmware before replacing it.** The vendor image is not
included here and must not be redistributed; a full 4 MB read over the serial
bootloader is the only reliable way back.

When the panel's Wi-Fi is gone, the USB serial port still works:

```sh
tools/flash_serial.py --dump stock.bin   # full 4 MB read; run before the first write
tools/flash_serial.py                    # write the newest build to 0x10000
tools/mon.py                             # reset and print the boot log
tools/serial_cmd.py state                # also test, reboot, bright N, wifi SSID PASS,
                                         # panel ACROSS DOWN [SERP] [INVCLK] [MODH]
```

`flash_serial.py` erases the OTA data partition before it writes. An earlier
over-the-air update leaves the bootloader pointed at the other app slot, and it
would keep booting the old image. Serial commands need no key, since they
assume physical access.

All three tools pick the one `/dev/cu.usbserial-*` adapter plugged in (its
number follows the USB port), or take `--port`. They need pyserial, which the
macOS system python3 lacks, so they re-run themselves under PlatformIO's Python
(`~/.platformio/penv/bin/python`). Opening the port resets the panel even with
`mon.py --no-reset`: macOS raises DTR and RTS on open, and RTS drives EN.

## Known limits

- Any client that opens `/stream` with an `X-Pxt-State` header replaces the
  device the relay tracks and its UDP token. Only the panel sends that header,
  and it needs the key, so this is the same rule `/device` already follows:
  one panel per relay.
- The panel's LEDs jam its own Wi-Fi. At brightness 128, 1000-byte pings to it
  lost 9 to 14%; at brightness 0, 0 to 3%; 200-byte pings lost none. The signal
  is strong (-43 to -56 dBm) and the access point counts no failures, because
  the loss is on the panel's receive side. On TCP each loss stalls the stream
  behind a retransmit timer, which is what UDP frames avoid. Moving the ESP32's
  antenna away from the modules and their ribbon cable is the hardware fix.
- One TLS session at a time while starting up: the ESP32 needs a contiguous
  block for the RSA handshake, and two sessions do not fit.
- The UDP task stops for every TLS handshake and firmware download: it closes
  its socket and deletes itself, so its stack and every strip queued in lwIP
  go back to the heap first. It starts again once the handshake returns. With
  it running, handshakes after the first ran out of heap.
- The panel reports its state in an `X-Pxt-State` header on the stream request,
  so telemetry costs no second TLS session. A relay that never sees the panel
  reconnect will show a stale `device_age`. The `_sent` field in `/device` does
  stay current. On UDP (`path: udp`) it is the number of whole frames the
  panel reports in its hello, for the boot named in the header. On the stream
  (`path: tcp`) it counts frames written to the panel since that connect.
- The relay keeps no history: a client that reconnects gets the newest frame.
- Posting frames straight to the panel's HTTP API at 15 a second wedged its web
  server: it still answered ping, HTTP stopped, and only a power cycle brought
  it back. The tools here stay at or below about 11 (`mirror.js` about 11,
  `orderbook.js` 8 by default), which has held.

`src/relay_ca.h` pins two Let's Encrypt roots: ISRG Root X1 and ISRG Root YE.
X1 alone verifies any Let's Encrypt chain. YE is there for heap. The relay's
chain runs leaf, YE2, Root YE, X2, X1. Trusting YE lets the TLS library stop at
YE2's parent and skip X1's RSA-4096 signature over X2. That check needs more
heap than the panel has once UDP is running. A relay on any other certificate
needs its own root pasted there, or the panel falls back to unverified TLS
after five rejected certificates, and retries the verified chain every 30
minutes.

## License

MIT.
