# axis.py — a modern local GUI for old AXIS network cameras

A single-file replacement web interface for AXIS network cameras running firmware 4.x
(VAPIX 2), plus a receiver for the images the camera uploads when it detects motion.

Cameras of this generation are still perfectly good hardware, but their built-in web
interface no longer works: motion detection needs a Java applet, and live video needs
ActiveX or a Java applet. No current browser runs either. This talks to the camera's CGI
endpoints directly instead, so everything works in a normal browser again.

## What it does

- **Live video.** The camera's MJPEG stream, proxied into a plain `<img>` tag. No plugin.
- **Motion detection windows.** Drag and resize the detection rectangles directly on the
  live image, with sliders for object size, history and sensitivity, and a live activity
  bar showing the measured level against the trigger threshold.
- **Motion upload.** Point the camera at this server and it posts JPEG images (or MP4
  clips) on every motion event. Under **Recordings**, images are grouped back into events
  by capture time and listed newest first, with a viewer beside the list for stepping
  through an event frame by frame or playing it back as a loop. The list is read straight from the upload directory,
  so it survives a restart and does not grow in memory.
- **Every camera setting.** All parameters the camera exposes, grouped into sections in a
  left-hand menu, editable and saved back in a single request. The form is built from the
  camera's own parameter schema, so enumerated settings are dropdowns with exactly the
  values that camera accepts, numbers carry their real minimum and maximum, and every field
  is labelled with the camera's own name for it. Nothing about the parameter set is
  hardcoded, so it adapts to whatever model it is pointed at.
- **Push notifications.** One notification per motion event, not per image, sent to an
  [ntfy](https://ntfy.sh) topic with an animated GIF of the event attached so it can be
  judged from the phone without being on the home network. A cooldown keeps a busy camera
  from emptying the battery. Off unless `NTFY_URL` is set.
- **Maintenance.** System log, server report, configuration backup, restart, factory reset.
- **Test trigger.** Fire a motion event from the GUI using the camera's virtual web-button
  input, so you can test the whole chain without walking to the camera. It holds the input
  high for six seconds, because a shorter pulse yields pre-trigger frames but no post-trigger
  ones, and an instantaneous one is missed entirely.

## Requirements

- Python 3.9 or newer
- `flask` and `requests` — that is the entire dependency list
- An AXIS camera with firmware 4.x and an account with administrator rights

## Running it

Put the camera credentials in a file, one line, `username:password`:

```sh
echo 'root:yourpassword' > .axis-creds
chmod 600 .axis-creds
```

Then start it:

```sh
AXIS_HOST=192.0.2.10 python3 axis.py
```

Open `http://localhost:6001/`.

### Configuration

All configuration is environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `AXIS_HOST` | required | Camera hostname or IP |
| `AXIS_CREDS` | `.axis-creds` | File containing `username:password` |
| `UPLOAD_DIR` | `./uploads` | Where uploaded images are written |
| `PORT` | `6001` | Port the web interface listens on |
| `UPLOAD_PORT` | `PORT + 1` | Port the camera uploads to |
| `ADVERTISE_HOST` | detected | Address the camera uploads to, `host` or `host:port` |

Do not use port 6000. Chrome, Edge and Firefox all refuse to open it, because it is on
their blocked-port list.

`ADVERTISE_HOST` is only needed when this server cannot be reached on the address it sees
itself as having, which happens behind NAT or a reverse proxy. On a normal LAN it is
detected from the route to the camera and you can leave it unset.

## Deploying it

Run it as a service rather than from a shell, so it survives reboots and crashes. There is
a systemd unit in `axis.service` and a matching environment file in `axis.env.example`.

```sh
adduser --system --group --home /opt/axis axis
install -d -o axis -g axis /opt/axis /srv/axis-uploads
install -o axis -g axis axis.py /opt/axis/
printf 'root:yourpassword\n' > /opt/axis/.axis-creds
chown axis:axis /opt/axis/.axis-creds && chmod 600 /opt/axis/.axis-creds
cp axis.env.example /etc/axis.env   # then edit AXIS_HOST and UPLOAD_DIR
cp axis.service /etc/systemd/system/
systemctl enable --now axis
```

The camera opens connections *to* this server, so it needs to be reachable from the camera's
network on both `PORT` and `UPLOAD_PORT`. Give the container or VM an address on the same LAN as the camera. If you
run it in a container with a bridged or NAT network instead, publish the port and set
`ADVERTISE_HOST` to the host's LAN address, otherwise the upload URL offered in the interface
will be an address the camera cannot reach.

Put `UPLOAD_DIR` on its own volume rather than the root filesystem. Measured over a month on
a camera watching a front door: images are 26–60 KB each and about thirteen per event, which
came to roughly 15 MB and 400 images a day. A camera triggering on sensor noise instead writes
about 150 MB a day, which fills a small root filesystem quickly.

Set `RETENTION_DAYS` to have old images deleted; see below.

### With Docker

There is a `Dockerfile`. It installs Flask, Requests and Pillow, copies `axis.py` and nothing
else, and runs as a non-root user.

```sh
docker build -t axis-retrofit .
docker run -d --name axis --network host \
  -e AXIS_HOST=192.0.2.10 \
  -e RETENTION_DAYS=90 \
  -v /etc/axis-creds:/run/secrets/axis-creds:ro \
  -v axis-uploads:/srv/axis-uploads \
  axis-retrofit
```

**Use host networking.** The address the camera is told to upload to is worked out from the
route to the camera, so in a bridged container it comes out as the container's internal
address — something like `172.17.0.2` — which the camera cannot reach. Nothing reports an
error: the camera accepts the setting, the event runs, and no image ever arrives. If you must
run bridged, publish both ports and set `ADVERTISE_HOST` to an address on the camera's network:

```sh
docker run -d --name axis \
  -e AXIS_HOST=192.0.2.10 -e ADVERTISE_HOST=192.0.2.20:6002 \
  -p 6001:6001 -p 6002:6002 \
  -v /etc/axis-creds:/run/secrets/axis-creds:ro \
  -v axis-uploads:/srv/axis-uploads \
  axis-retrofit
```

Credentials are a mounted file rather than an environment variable, so they stay out of
`docker inspect`. The default path inside the image is `/run/secrets/axis-creds`; the file is
one line, `username:password`.

Put the uploads on a named volume. `RETENTION_DAYS` matters more here than under systemd,
because a volume nobody looks at is easier to let grow.

The image has a `HEALTHCHECK`, and it queries `/api/camera-address` rather than anything that
talks to the camera. A camera on this hardware can take 67 seconds to answer, or may have
changed address; neither means the container is broken, and a healthcheck that confounded the
two would restart a perfectly good process.

### Retention

`RETENTION_DAYS` deletes uploads older than that many days. It is **unset by default, which
keeps everything** — upgrading this file should not start erasing an archive. A sweep runs at
startup and then once a day.

At the ~15 MB a day above, 90 days is around 1.4 GB and 30 days around 450 MB, so pick from
how far back you want to be able to look rather than from the size. Keeping the directory to
tens of thousands of files rather than hundreds also keeps the event list quick to build,
since it is read from the directory on every request.

A picture ages out on the date the **Recordings** list shows it under, so what you see is what
gets deleted. Only files this program wrote itself are ever removed: anything else in the
directory, including subdirectories and symlinks, is left alone.

There is no size cap. If you want one — a noise-triggering camera can fill a volume well
inside the retention window — that is a contribution worth having.

### Setting up motion upload

Open the **Capture** section. Leave **Upload to** on **This server** and the address the
camera can reach this server on is filled in for you; pick **Another server** to type a
different one. Press **Test connection** to have the camera verify it can reach that
address, then **Save**. That creates the HTTP event server and the upload action on the camera, and
enables the event. **Trigger event now** fires a test event.

Choose **JPEG images** unless you want video. With **MP4 clips** the camera uploads one
recording per event instead of a burst of stills, which is easy to select by accident and
then looks like nothing is arriving if you are watching for images.

### Notifications

Set `NTFY_URL` to a topic URL and every motion event produces one push. The attachment is a
320x240 GIF of the whole event, which lands around 350 kB for a typical thirteen-image event;
events longer than twelve images use every other frame so a long one does not balloon.

With Pillow missing, a single JPEG is sent instead: the largest file in the event, on the
theory that a busier picture compresses worse. Measured over 59 real events that guess names
the same frame as the real comparison 19% of the time and is in its top three 44%, against
6% for chance — better than nothing, but the reason to install Pillow is that this part is
genuinely weak without it.

Tapping the notification opens the **Recordings** section. That link uses the same host the
camera uploads to, on the web port; a reverse proxy in front of this would need its own
setting.

`NOTIFY_COOLDOWN` is the seconds of quiet after a notification before another is sent, 600 by
default. A camera watching a busy spot can produce tens of events a day. Suppressed events
are still recorded and still appear under Recordings — only the push is skipped, and the log
says so.

Pillow is an optional extra, imported only when a notification is built, so the two-dependency
promise holds for anyone who does not want pictures in their notifications. On Debian it is
`python3-pil`.

### Monitoring

A camera that stops working is invisible by default. No uploads arrive, so no notifications
are sent, and no notifications is exactly what a quiet week looks like. Two different failures
hide this way, and both have happened here:

- **The camera stops answering** — power, WiFi, hardware, or a DHCP lease that moved it.
- **The camera answers but records nothing** — a `FileFormat` other than `jpg` disables
  uploading silently, and event settings sometimes need the event toggled off and on before
  the camera's scheduler reloads them. Both are described below.

`HEALTH_INTERVAL` seconds apart, the camera is asked for a single parameter. That costs 24
bytes and a tenth of a second, against 17 kB and five seconds for the full list, and the reply
carries the model name — so it also catches an impostor, which matters because DHCP really
does hand a camera's old address to other devices. If the camera answers but nothing has
arrived for `UPLOAD_SILENCE` seconds, that is reported as its own failure.

Alarms go to ntfy with high priority, and recovery is reported too, so a problem that fixes
itself does not leave you wondering. Only changes of state are sent: a camera down for a week
produces one notification, not a hundred and sixty-eight.

The 24-hour default for `UPLOAD_SILENCE` comes from measurement rather than taste. Over 31
days and 11 278 uploads on a camera watching a front door, the longest normal silence was 17.9
hours; alarming at 3 hours would have cried wolf 54 times, at 12 hours 15 times, and at 24
hours never. A camera watching somewhere busier can afford a much lower value.

A check against a camera that has gone away takes about four and a half minutes to fail:
the connect timeout is deliberately long because this hardware legitimately stalls for 67
seconds, and `Camera` retries once. So an alarm arrives up to roughly `HEALTH_INTERVAL` plus
five minutes after the camera dies, and while that check is outstanding it holds the camera
lock, which will delay live video. Both are consequences of the camera's own behaviour rather
than of the monitoring, and neither matters much when the camera is already dead.

Set `HEALTH_INTERVAL=0` to turn all of this off, and no extra connections are made.

## Things worth knowing about this hardware

**Connections to the camera can take 35 or 67 seconds.** Firmware 4.x runs Linux 2.6.23
with `tcp_tw_recycle` enabled, which silently drops SYN packets for up to 60 seconds after
a closed connection if the client's TCP timestamp is lower than the previous one. Modern
clients randomise that timestamp per connection, so roughly every second connection stalls
until a SYN retransmit gets through. This is a camera-side bug that cannot be fixed from
here, so the code minimises the number of connections, serialises them, and uses a long
connect timeout. You can avoid it entirely on the client side by disabling TCP timestamps
toward the camera:

```sh
# macOS (until reboot)
sudo sysctl -w net.inet.tcp.rfc1323=0
# Linux
iptables -t mangle -A OUTPUT -d <camera-ip> -p tcp --syn -j TCPOPTSTRIP --strip-options timestamp
```

**The camera's HTTP client waits for the connection to close.** It ignores Content-Length
in the response and reads until the server hangs up. A WSGI server that keeps the socket
open leaves it waiting, and after 60 seconds it abandons the upload, logs `Timeout waiting
for response from server`, and retries the same picture. The visible symptom is exactly one
image per event no matter how large the pre- and post-trigger buffers are. This is why
uploads are handled by a small dedicated listener on `UPLOAD_PORT` that shuts the connection
down explicitly, rather than by a route in the web application.

**The event file format has exactly two working values, `jpg` and `mp4`.** The parameter is
typed as a free string in the camera's own schema, so it accepts anything, and any other
value silently disables uploading. `jpeg` fails this way, and so does `mjpeg`, even though
the camera lists MJPEG among its image formats. The event still runs and the camera's log
shows the task starting; nothing is produced and nothing is reported.

**Event settings can need the event toggled off and on to take effect.** Writing an event
parameter updates the configuration file, but the camera's task scheduler does not always
reload it. When it does not, recording keeps running with the previous settings and no
uploads arrive. Writing `root.Event.E0.Enabled` forces the reload, so saving from the Capture
section is always safe; changing event parameters in the raw parameter editor is not, and
should be followed by toggling the event off and on.

**Uploads are not multipart.** The camera posts the raw image as the request body with
`Content-Type: image/jpeg` and the filename in `Content-Disposition`. A receiver that only
looks for multipart form files will silently store nothing.

**A camera that changes address fails silently in half.** Uploads and notifications keep
working, because the camera pushes to this server, while live video, the parameter editor,
Capture and the test trigger all break, because those talk to the camera. Nothing in the half
that still works hints at the half that does not, and on DHCP without a reservation this
happens: twice here it went unnoticed for days. So every upload's source address is compared
against `AXIS_HOST`, a warning naming both is logged once per new address, and the interface
shows a banner. The address is only ever reported, never used: anything on the network can
post to the upload port, so treating the sender as the camera would let one JPEG redirect the
credentials. Check the address before acting on the warning.

**The camera's clock is wrong for an hour after every power cut.** It boots at the Unix
epoch and polls NTP only once an hour, so everything captured in between carries a
`70-01-01` stamp in its filename. Read as a two-digit year that becomes 2070, which sorts
the whole event into the future and parks it at the top of the recording list ahead of
everything real. The receive time this program prefixes to each filename comes from the
host's own clock and is always right, so `capture_time()` prefers the camera's stamp but
only while the two agree to within a day: wide enough for the camera running local time
against a UTC host, narrow enough to catch a clock that never synced. On a camera that
loses power often, shorten `root.Time.NTP.Update` from its default of one hour.

**MP4 clips use MPEG-4 Part 2, which modern players refuse.** The camera writes a valid
file with both tracks, video as `mp4v` and audio as AAC, but QuickTime, Preview and Safari
dropped MPEG-4 Part 2 support, so they play the audio and show nothing. The video is fine:
VLC, IINA, mpv and ffmpeg all decode it. Convert a clip with

```sh
ffmpeg -i clip.mp4 -c:v libx264 -c:a aac clip-h264.mp4
```

This is why JPEG is the better default. Stills need no codec support at all.

**Noise triggers motion.** If the measured activity level sits above the threshold with an
empty room, the camera will upload continuously. Lowering sensitivity usually helps more
than raising object size, because it reduces the measured level rather than moving the
line above it.

## Security

- **The camera stores passwords in cleartext**, including SMTP credentials, and hands them
  out through the parameter list and the server report to anyone who can authenticate.
  Treat the server report as a secret and do not paste it anywhere.
- **Do not expose this server to the internet.** It has no authentication of its own and it
  holds your camera credentials.
- Parameters that can make the camera unreachable, such as the IP address, boot protocol and
  web server port, are marked in the interface and require an extra confirmation. They are
  flagged, not blocked, so you can still move the camera to a new address.

## Tested on

| Model | Firmware | Status |
|---|---|---|
| AXIS 207W | 4.44.2 | Working, all features |

Other firmware 4.x cameras use the same VAPIX 2 API and should work, but none have been
tested. Reports of what works and what does not are very welcome, especially the model,
firmware version, and any parameter groups that behave differently.

## Not implemented

Deliberately left out, and good places to contribute:

- Restoring a configuration backup (`restore.cgi`). Backup download works; restore is done
  in the camera's own page.
- Hard factory default (`hardfactorydefault.cgi`), which erases the network configuration
  and makes the camera unreachable.
- Adding and removing camera users (`pwdgrp.cgi`).
- Audio transmit and receive.
- Multiple cameras. One instance talks to one camera, set by `AXIS_HOST`. Running several
  instances on different ports works today; a single instance with a camera picker does not.
- A size cap on the upload directory. `RETENTION_DAYS` handles age, but nothing stops a
  misconfigured camera filling the volume inside the retention window.
- Translations. The interface is English only, with no i18n layer. One would be welcome if
  anyone actually needs it.

## License

MIT. See `LICENSE`.
