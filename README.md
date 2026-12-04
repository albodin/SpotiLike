# SpotiLike

A physical "like" button for Spotify. Press it and the song that's playing gets
added to (or removed from) your Liked Songs. Its light shows whether the current
song is liked. It runs on a Raspberry Pi Zero W or Zero 2 W with the
[Uno IR](https://github.com/albodin/Uno_IR_KMK) one-key board plugged into its
USB port, and it's set up and controlled from your phone or computer.

## What you need

- Raspberry Pi Zero W / Zero 2 W (or any Pi) with Raspberry Pi OS Lite 32-bit,
  Bookworm or newer
- The Uno IR board running the firmware from
  [Uno_IR_KMK](https://github.com/albodin/Uno_IR_KMK) (`board/` folder), and a
  micro-USB OTG adapter
- A Spotify app at <https://developer.spotify.com/dashboard>. Its owner needs
  Spotify Premium, and anyone else who uses it goes under *User Management*
  (up to 5). The SpotiLike page lists the Redirect URIs to add.

## Install on the Pi

1. Flash Raspberry Pi OS Lite with Raspberry Pi Imager. In its settings, set a
   username, your Wi-Fi, and turn on SSH with **public-key** login.
2. Copy this folder to the Pi and run the installer:

   ```sh
   scp -r SpotiLike pi@raspberrypi.local:
   ssh pi@raspberrypi.local
   sudo ./SpotiLike/deploy/install.sh
   ```

   It prints the setup hotspot's name and password. Write them down.
3. On a phone or computer on the same Wi-Fi, open `http://spotilike.local/`. Tap
   **Pair this device** and press the button when the light breathes blue.
4. Under **Spotify**, paste your app's Client ID, then tap **Log in with
   Spotify** and approve. Accept the one-time "not private" warning (see below).

Re-run the installer any time to update. Settings, the Spotify login and paired
devices are kept in `/var/lib/spotilike`.

Installer options: `--hostname NAME`, `--no-wifi-setup`, `--keep-bluetooth`.

## Using it

These are the defaults. Change what each press does, and the timings, under
**Button** in the web page.

| Button | Does |
| --- | --- |
| Press | Like / unlike the song playing right now |
| Double-press | Skip to the next song (needs Spotify Premium) |
| Triple-press | Go back to the previous song (needs Spotify Premium) |
| Hold 1 s, release when it turns cyan | Pause or resume (needs Spotify Premium) |
| Press while the light breathes blue | Approve the device that's asking to pair |
| Hold 5 s, release when it turns white | Start the Wi-Fi setup hotspot |

| Light | Means |
| --- | --- |
| Green / red | Liked / not liked (dim when paused) |
| Off | Nothing playing |
| White flash | Press received |
| Cyan flash | Skipping to the next or previous song |
| Amber flash | Couldn't do it (nothing playing, error) |
| Steady amber | Spotify or network problem (details in the web page) |
| Breathing blue | A device is waiting to pair |
| Breathing white | Wi-Fi setup hotspot is on |
| Breathing purple | Spotify isn't connected yet |

### Changing Wi-Fi (new router, moving house)

If the Pi can't reach any known network for about 90 seconds, or you hold the
button for 5 s, it starts a hotspot called `SpotiLike-XXXX`. Join it from a
phone or computer using the password from the installer, which the web page
also shows under Wi-Fi. The setup page opens by itself; pick your network. The
hotspot turns off as soon as the Pi joins your Wi-Fi. If nobody uses the
hotspot for 10 minutes, the Pi tries its known networks again.

### Logging in to Spotify

After you approve SpotiLike on Spotify's site, your browser warns once that the
connection to `spotilike.local` "isn't private", because the Pi uses a
certificate it made itself:

- **iPhone:** Safari usually keeps loading instead of showing the warning. Lock
  the phone, wait about 15 seconds, and unlock it to see it. Tap Show Details,
  then visit this website, then Visit Website. If it's stuck loading again,
  pull down to reload. You only need to do this once.
- **Other browsers:** Advanced, then Proceed (or Accept the Risk).

If that doesn't work, use **Trouble? Log in with copy and paste
instead** on the login screen.

## Security

- **Pairing needs the physical button.** A device only gets control after
  someone presses the button. It then holds a random session cookie
  (HttpOnly, SameSite=Strict); the Pi stores only a hash of it. Paired devices
  can be removed from the web page.
- **Local network only.** The web page refuses clients that aren't on a
  private network or on one of the Pi's own subnets, so an exposed IPv6
  address or a port forward doesn't put it on the internet. Don't port-forward
  it anyway.
- **Web protections.** Host-header checking stops DNS-rebinding attacks. Every
  change needs a custom header and a same-origin request, which blocks CSRF. A
  strict Content-Security-Policy is set, and nothing is loaded from other
  sites.
- **Secrets.** There's no Spotify client secret (PKCE). The Spotify token
  never reaches the browser and is stored mode 0600 in a 0700 directory. Login
  requests are checked with a one-time `state` value. That value is also the
  only thing that lets Spotify's redirect into `/callback`, because no session
  cookie comes with it.
- **Least privilege.** The service runs as its own `spotilike` user. Its only
  extra access is the serial port (`dialout`) and ports 80 and 443, plus a polkit rule
  that lets it manage Wi-Fi through NetworkManager. It runs under a tight
  systemd sandbox, and the code in `/opt/spotilike` is owned by root, so the
  service can't modify itself.
- **Setup hotspot.** It uses WPA2 with a random per-device password, so your
  Wi-Fi password isn't sent over an open network. It's off whenever the Pi is
  on your Wi-Fi.
- **The OS.** Automatic security updates are turned on, and Bluetooth is
  turned off. The installer warns if SSH still accepts passwords.
- **Known trade-off.** The web page is plain HTTP on your home network. HTTPS
  for a `.local` address means certificate warnings on every device, and the
  worst someone already on your Wi-Fi could do is press your like button.

## Developing

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m spotilike --port 8080      # web UI on http://localhost:8080
PYTHONPATH=.:tests python -m unittest discover -s tests
```

Without `--wifi-setup` it never touches your network settings. Your user needs
to be in the `dialout` group to reach the button. To pick its serial port by
hand, put `"serial_port": "/dev/ttyACM1"` in `~/.local/state/spotilike/settings.json`.

Layout: `spotilike/device.py` (USB serial link), `spotify.py` (API + PKCE
login), `controller.py` (button and LED logic), `wifi.py` (NetworkManager
hotspot), `web.py` + `static/` (web UI), `auth.py` (pairing and sessions),
`deploy/` (installer, systemd unit, polkit rule).
