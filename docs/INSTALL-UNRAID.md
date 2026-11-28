# Installing TideRip on Unraid — step by step

This guide takes you from nothing to TideRip running in your browser, with all of its traffic going through
your Mullvad VPN, reachable only from your home network (and over WireGuard when you're away).

**Time needed:** about 20–30 minutes the first time.

**What you need**

- Unraid 6.12 or newer, with Docker enabled (*Settings → Docker → Enable Docker: Yes*)
- The **Community Applications** plugin (the *Apps* tab). If you don't have an *Apps* tab, install it from
  <https://unraid.net/community/apps>.
- A paid **Tidal** subscription
- A **Mullvad** account (your account number)
- Optional: your **Plex** server, for suggestions and "Fill the gaps"

**How the pieces fit together**

```
 your browser (LAN / WireGuard) ──► :8686 ──► [ gluetun ]  ── Mullvad WireGuard tunnel ──► Tidal / Deezer
                                                  │
                                              [ TideRip ]  (shares gluetun's network)
                                                  │
                         /mnt/user/music  ◄───────┘──────►  Plex on your LAN (read-only)
```

TideRip runs "inside" the gluetun container's network, so everything it sends to the internet goes through
Mullvad. If the tunnel drops, gluetun blocks the traffic instead of letting it leak out over your home connection.
That's the kill switch.

---

## Part 1 — Make the Docker image available (one time)

GitHub builds the TideRip image automatically every time the code changes, and again once a week.

1. Open **<https://github.com/trev9575/TideRip/actions>**. The first run of **"Build & publish Docker image"**
   starts by itself after the code is pushed. Wait for the green ✓ (about 3–5 minutes).
2. Open **<https://github.com/trev9575?tab=packages>** and click **tiderip**.
3. **Is the TideRip repository public?**
   - **Yes:** click **Package settings** (right side) → **Change visibility** → **Public**. Then Unraid can download
     it without logging in. *Skip step 4.*
   - **No (private repo):** keep the package private and do step 4 instead.
4. *(Private only)* Let Unraid log in to GitHub's registry:
   1. On GitHub: your avatar → **Settings → Developer settings → Personal access tokens → Tokens (classic) →
      Generate new token (classic)**. Name it `unraid-ghcr`, tick only **`read:packages`**, set *No expiration*,
      then click **Generate**. Copy the token.
   2. In Unraid click the **`>_`** (Terminal) icon at the top right and run:
      ```bash
      docker login ghcr.io -u trev9575
      ```
      Paste the token when it asks for a password. You should see **Login Succeeded**.

---

## Part 2 — Get your Mullvad WireGuard key (one time)

1. Go to **<https://mullvad.net/account>** and log in with your account number.
2. Open **WireGuard configuration** (on the account page, under *Downloads* or *Devices*).
3. Choose **Linux** as the platform → **Generate key**.
4. Under *Select one or multiple exit locations* choose **your own country** (for example, *USA*).
   This matters: Tidal ties your account to a country, and a foreign exit can make more songs show as
   "not available".
5. Click **Download file**. Open the downloaded `.conf` file in Notepad. You need two values:
   - `PrivateKey = ` → a long string ending in `=`, e.g. `wOEI9rqqbDwnN8/Bpp22sVz48T71vJ4fYmFWujulwUU=`
   - `Address = ` → use **only the first part** (the IPv4 one), e.g. `10.64.222.21/32`

Keep this file private. The private key is what lets a device use your Mullvad account.

---

## Part 3 — Install the gluetun VPN container

1. In Unraid, open the **Apps** tab and search for **gluetun**. Install the one whose repository is
   **`qmcgaw/gluetun`**.
2. On its settings page, fill in (click **Show more settings…** if a field isn't visible):

   | Setting | Value |
   |---|---|
   | **Name** | `gluetun` *(keep it exactly this — TideRip connects to it by name)* |
   | `VPN_SERVICE_PROVIDER` | `mullvad` |
   | `VPN_TYPE` | `wireguard` |
   | `WIREGUARD_PRIVATE_KEY` | the `PrivateKey` from Part 2 |
   | `WIREGUARD_ADDRESSES` | the IPv4 `Address` from Part 2, e.g. `10.64.222.21/32` |
   | `SERVER_COUNTRIES` | your country, e.g. `USA` *(or `SERVER_CITIES`, e.g. `New York NY`)* |
   | `FIREWALL_OUTBOUND_SUBNETS` | **your home network**, e.g. `192.168.1.0/24` — see the tip below |
   | `TZ` | your time zone, e.g. `America/New_York` |

   **Tip: finding your home network.** Your Unraid server's IP is on the *Dashboard* (e.g. `192.168.1.50`).
   Replace the last number with `0/24` → `192.168.1.0/24`. This lets TideRip reach Plex and your browser on the
   LAN while everything else goes through Mullvad.

3. **Publish TideRip's port on gluetun.** Because TideRip will share gluetun's network, its web port has to be
   opened on *this* container. At the bottom click **Add another Path, Port, Variable, Label or Device**:
   - Config Type: **Port** · Name: `TideRip web` · Container Port: `8686` · Host Port: `8686` · Connection Type: **TCP**
   - Click **Add**.
4. Click **Apply**. When it's done, click **Done**.
5. Check it connected: on the **Docker** tab click the gluetun icon → **Logs**. Within a minute you should see lines
   like `Public IP address is 185.x.x.x (United States …)` and `healthy!`. If you see repeated errors instead,
   re-check the key and address from Part 2.

---

## Part 4 — Install TideRip

### 4a. Add the TideRip template to Unraid

1. Click the **`>_`** (Terminal) icon at the top right of Unraid and paste this one line:

   ```bash
   wget -O /boot/config/plugins/dockerMan/templates-user/my-TideRip.xml https://raw.githubusercontent.com/trev9575/TideRip/main/unraid/tiderip.xml
   ```

   *(Private repository? That download needs a login. Open `unraid/tiderip.xml` on GitHub, click **Raw**, copy
   everything, then in the terminal run `nano /boot/config/plugins/dockerMan/templates-user/my-TideRip.xml`,
   paste, and press Ctrl+O, Enter, Ctrl+X.)*

2. Close the terminal.

### 4b. Create the container

**Before you start:** on the **Docker** tab, **gluetun** is running (green) and its logs show `healthy!`, and its port
mapping is **Host 8686 → Container 8686** (or another free host port, e.g. 8687 — use that number below instead).

**Open the form**

1. Go to the **Docker** tab, scroll to the bottom and click **Add Container**.
2. At the top right of the form, click the **Basic View** switch so it says **Advanced View**. Some fields below only
   show up in Advanced View.
3. Click the **Template** dropdown, scroll down to **[ User templates ]** and pick **TideRip** (it sorts alphabetically,
   so scroll if you don't see it). The form fills in by itself: Name `TideRip`, Repository
   `ghcr.io/trev9575/tiderip:latest`, plus an icon, a description and the folder fields.

**Send its traffic through gluetun**

4. Find **Network Type** and open the dropdown:
   - **If you see "Container":** choose it. A new row, **Container Network**, appears; choose **gluetun** there. Then
     check that **Extra Parameters** (Advanced View) contains only `--user 99:100`.
   - **If there's no "Container" option:** choose **None**. Then find **Extra Parameters**, delete what's there and type
     exactly: `--user 99:100 --net=container:gluetun`
5. Find **WebUI** (Advanced View) and change it to `http://[IP]:8686/`, using gluetun's host port if you changed it.
   This makes *WebUI* in TideRip's Docker menu open the right page.

**Remove TideRip's own port**

6. Scroll down to the row **Web UI port: 8686**. Click **Remove** at the right end of that row and confirm. A container
   that uses gluetun's network can't publish ports of its own; gluetun already does that (Part 3 step 3).

**Folders**

7. **Appdata (settings, Tidal sign-in):** leave it as `/mnt/user/appdata/tiderip`. Unraid creates the folder.
8. **Music share:** click the field and pick your music share in the file picker, or type `/mnt/user/music`. This is
   where downloads are saved; inside TideRip it's called `/music`.

**Optional settings**

9. **Password:** leave it empty, or set one if you want an extra lock on the page.
10. Leave **UMASK**, **Allowed networks** and **Extra allowed hostnames** as they are.

**Create it**

11. Scroll to the bottom and click **Apply**. A window shows Unraid downloading the image (`Pulling image…`). The
    first time takes a minute or two.
12. When it says **"The command finished successfully!"**, click **Done**.

**Check it's working**

13. On the **Docker** tab, TideRip shows as **started** (green icon).
14. Click the TideRip icon → **Logs**. You should see `TideRip <version> on port 8686 - local network only (…)`.
    (8686 is the port inside the container; gluetun's host port points to it.)
15. In your browser, open `http://<your-unraid-ip>:8686`, or the host port you gave gluetun.
16. In TideRip, open **Settings → Connection & VPN → Check VPN**. It should say **✓ Traffic goes through Mullvad**.

**If Apply shows an error**

| Error | Fix |
|---|---|
| `conflicting options: port publishing and the container type network mode` | The Web UI port row is still there. Remove it (step 6) and Apply again. |
| `cannot join network of a non running container` | Start **gluetun** first, then Apply again. |
| `No such container: gluetun` | The VPN container has a different name. Use its exact name from the Docker tab (case-sensitive) in step 4. |
| `pull access denied` / `unauthorized` | The image isn't public yet. Do Part 1 step 3 (set the package to **Public**). |
| `manifest unknown` | GitHub hasn't finished building the image. Wait for the green ✓ under *Actions* on GitHub, then Apply again. |

> **Without a VPN?** Skip Part 3, and in Part 4b leave Network Type as **Bridge** and keep the Web UI port. Everything
> else is the same.

---

## Part 5 — First run

1. Open **`http://<your-unraid-ip>:8686`** (e.g. `http://192.168.1.50:8686`), or `http://tower:8686` if your
   server is called *tower*.
2. **Sign in to Tidal:** click **Log in to Tidal**. A Tidal page opens: sign in and approve TideRip. The page updates
   by itself when you're done.
3. Go to **Settings** and work down the page:
   1. **Connection & VPN → Check VPN.** It should say **✓ Traffic goes through Mullvad**. If it doesn't, stop here
      and see *Troubleshooting*.
   2. **Downloads → Save music to:** `/music` (your music share), or a sub-folder like `/music/Tidal`.
   3. **Audio quality:** *Hi-Res FLAC* if your Tidal plan includes it, otherwise *CD-quality FLAC*.
   4. **File & folder names:** pick the **Plex / Jellyfin** preset and click **Save naming**. Downloads are then
      filed as `/music/Artist/Album (Year)/01 - Title.flac`, which Plex picks up cleanly.
   5. **Your library → Plex server:** the address is usually `http://<your-unraid-ip>:32400`. For the **Plex token**:
      open Plex in your browser → any album → **⋯ → Get Info → View XML**. In the address bar of the page that
      opens, copy the value after `X-Plex-Token=`. Paste it, click **Test connection**, pick your music library and
      click **Use this library**. TideRip only ever *reads* from Plex.
4. Try it: search for an album, open it, press **⬇ Download album**, and watch the **Downloads** page.
5. When it finishes, Plex picks it up on its next library scan (or click *Scan Library Files* in Plex).

---

## Part 6 — Using it away from home (WireGuard)

TideRip refuses anyone who isn't on your home network, and that includes people on the internet even if a port is
forwarded. To use it away from home, connect to your home network with Unraid's built-in WireGuard:

1. Unraid **Settings → VPN Manager**. If you don't have a tunnel yet: **Add Tunnel** → set *Local endpoint* to your
   home's public IP or DDNS name → **Apply**.
2. **Add Peer** → *Peer type of access:* **Remote access to LAN** → **Apply** → click the eye icon to show the QR code.
3. On your phone, install the **WireGuard** app, add a tunnel by scanning the QR code, and turn it on.
4. Forward the WireGuard UDP port (default **51820**) on your router to your Unraid server, as Unraid shows you.
   **Only forward WireGuard. Never forward 8686.**
5. With WireGuard on, open `http://<your-unraid-LAN-ip>:8686` as if you were at home. WireGuard clients get
   `10.253.x.x` addresses, which TideRip allows by default.

---

## Part 7 — Updating

TideRip is rebuilt automatically whenever its code changes, and every Monday to pick up the latest streamrip.

- **Manual:** Unraid **Docker** tab → **Check for Updates** (at the bottom). If TideRip shows **update ready**, click
  it → **Apply update**. Your settings, Tidal sign-in and download history are kept (they live in
  `/mnt/user/appdata/tiderip`).
- **Automatic:** install **CA Auto Update Applications** from the *Apps* tab and enable it for TideRip (and gluetun).
- **After gluetun updates or restarts, restart TideRip too.** It shares gluetun's network and loses its connection
  when gluetun is recreated.
- **Settings → Updates** inside TideRip tells you when a newer version exists on GitHub.

---

## Troubleshooting

| What you see | What to do |
|---|---|
| **"TideRip is only available on your local network"** | You're not on your LAN or WireGuard, or a reverse proxy is in front of it. Connect WireGuard first. If your LAN uses unusual addresses, add them to *Allowed networks* (Advanced View in the template). |
| **"Open TideRip by the server's IP address or local hostname"** | You used a domain name. Use the IP or `tower`, or add the name to *Extra allowed hostnames*. |
| **Port 8686 is already used by another container** | Change only the *host* side. With gluetun: edit **gluetun** → TideRip web port → Host Port `8687` (keep Container Port `8686`) → Apply, then restart TideRip. Without VPN: edit TideRip → Web UI port `8687`. Then open `http://<unraid-ip>:8687`. Don't change `TIDERIP_PORT`. |
| **Page doesn't load at all** | Is gluetun running and *healthy* (Docker tab)? Is port 8686 published on **gluetun**, and removed from TideRip? Restart TideRip after gluetun. |
| **Check VPN says "Not using Mullvad"** | TideRip isn't on gluetun's network. Re-check Part 4b step 3. |
| **Can't reach Plex** | Set `FIREWALL_OUTBOUND_SUBNETS` on gluetun to your LAN (Part 3) and restart both containers. Use the Plex server's LAN IP, not `localhost`. |
| **Unraid can't download the image ("denied" / "unauthorized")** | The package is private. Make it public (Part 1 step 3) or log in (Part 1 step 4). |
| **"Tidal says too many requests (HTTP 429)"** | Normal when you queue a lot. TideRip pauses and resumes on its own. Search switches to Deezer automatically meanwhile, and anything you queue downloads once Tidal is ready. |
| **Songs marked "Not available on Tidal"** | Region-locked or withdrawn on Tidal. TideRip tries another version automatically. Make sure gluetun exits in your own country. |
| **Downloaded files have the wrong owner or permissions** | Keep `--user 99:100` and `UMASK=000` (the defaults), then run *Tools → Docker Safe New Perms* once. |
| **Something else** | Docker tab → TideRip icon → **Logs**, and *Downloads → Details (log)* inside TideRip. |

## Uninstalling

Docker tab → TideRip icon → **Remove** (tick *also remove image*). Delete `/mnt/user/appdata/tiderip` to remove your
settings and Tidal sign-in. Your downloaded music isn't touched.
