# Plain-Language Install & Operations Guide

For one click windows install, see the windows .exe in releases.


To install directly or run on another system (Linux, Mac).

---

## 1. Installing and Starting on Your Main Computer

Choose one reliable desktop computer (or small office mini-PC) in your building to act as your **host computer**. That computer stores your collection folder (`data/`) and serves the database to your web browser.

### Step 1: Install Python 3.12 (once)
- **Windows:** Download the Python 3.12+ installer from `python.org`. On the first installer screen, check **"Add python.exe to PATH"**, then click **Install Now**.
- **macOS:** Download the macOS Python 3.12+ universal installer from `python.org` and double-click through the package wizard (or run `brew install python@3.12` if Homebrew is installed).
- **Linux (Ubuntu / Debian / Mint):** Python 3.12 is preinstalled on Ubuntu 24.04+. Ensure `venv` is installed with:
  ```bash
  sudo apt update && sudo apt install -y python3 python3-venv
  ```

### Step 2: Set up the application folder (once)
Open **PowerShell** (Windows) or **Terminal** (macOS / Linux) inside the `Collections_Database` folder:

- **Windows (PowerShell):**
  ```powershell
  py -3.12 -m venv .venv
  .\.venv\Scripts\pip install -r requirements.txt
  ```
- **macOS / Linux:**
  ```bash
  python3 -m venv .venv
  .venv/bin/pip install -r requirements.txt
  ```

### Step 3: Start the database
- **Windows:** `.\.venv\Scripts\python run.py`
- **macOS / Linux:** `.venv/bin/python run.py`

Your default web browser will open automatically to `http://127.0.0.1:8000/setup`. Fill out the three short setup questions:
1. **Institution name** and your **first Administrator username & password** (at least 8 characters).
2. **Optional features** (**Exhibitions** is on by default; check **Loans** if you lend or borrow objects—you can toggle either anytime later without losing data).
3. **Automatic backup frequency** (**Every day** or **Every week** recommended).

---

## 2. Connecting Other Computers in Your Building

By default, only the host computer can open the database (`127.0.0.1`). When you want colleagues or volunteers at other desks or tablets on your office Wi-Fi to sign in:

1. Sign in as an **Administrator** and click the **Settings gear icon** (`⚙`) in the top-right corner.
2. Under **Settings → General**, check **"Allow other computers on this network (`0.0.0.0`)"**.
3. If your computer has more than one network adapter (for example, both Ethernet and Wi-Fi), choose your main office network IP under **Primary LAN IP address to display**.
4. Click **Save general settings**, then **stop and restart `run.py`** so the app begins listening on your local network.
5. Return to **Settings → General** and look at the **Connect other computers** box:
   - Click **Copy URL** (for example, `http://192.168.1.50:8000`) and bookmark it on your colleagues' computers, **or**
   - Point an iPad or tablet camera at the **QR code** on screen to open it directly.
6. Create individual accounts for staff and volunteers under **Settings → Users & permissions**.

---

## 3. Firewall Prompts Explained (Windows, macOS, Linux)

The first time you restart the app after enabling **"Allow other computers on this network"**, your operating system's firewall may ask for permission:

- **Windows (Windows Defender Security Alert):**
  - *Windows Installer (`Shoebox-Setup.exe` with Always-On Host):* Automatically adds an inbound Windows Firewall rule for **Private** and **Domain** (institutional Active Directory) networks, while keeping **Public** networks (airports, coffee shops) blocked. If your office PC's network was accidentally marked **Public** by Windows, open **Windows Settings → Network & internet → Properties** on the host computer and change **Network profile type** to **Private**.
  - *Python source install:* A popup titled *"Windows Defender Firewall has blocked some features of Python"* appears.
  - Check **Private networks** (and **Domain networks**, if shown).
  - **Uncheck** *Public networks* (airports, coffee shops).
  - Click **Allow access**.
  - *If you missed the popup:* Open **Windows Security → Firewall & network protection → Allow an app through firewall → Change settings**, find `python.exe` (or `Shoebox.exe`), check **Private** (and **Domain**), and click **OK**.
- **macOS:**
  - If macOS Firewall is enabled (`System Settings → Network → Firewall`), a prompt asks *"Do you want the application Python to accept incoming network connections?"*—click **Allow**.
- **Linux:**
  - **Ubuntu / Mint (`ufw`):** If `sudo ufw status` is `active`, allow local-network traffic on port `8000`:
    ```bash
    sudo ufw allow from 192.168.0.0/16 to any port 8000 proto tcp
    sudo ufw allow from 10.0.0.0/8 to any port 8000 proto tcp
    ```
  - **Fedora / RHEL (`firewalld`):**
    ```bash
    sudo firewall-cmd --permanent --add-port=8000/tcp && sudo firewall-cmd --reload
    ```

---

## 4. Keeping the Address from Changing (DHCP Reservation or Static IP)

Office routers hand out local IP addresses (like `192.168.1.50`) automatically using **DHCP**. After a power outage or router reboot, the router might hand your host computer a different number (like `192.168.1.54`), which would break your colleagues' browser bookmarks.

**Recommended fix — Set a DHCP Reservation on your router (takes 3 minutes):**
1. Log into your office router's admin page (usually printed on a sticker on the router, such as `http://192.168.1.1`).
2. Look under **LAN Setup**, **DHCP Server**, or **Address Reservation**.
3. Select your host computer from the list of connected devices and click **Reserve** (or lock its current IP address to its MAC address).
4. Save settings. Your host computer will now always receive the exact same LAN IP address, so bookmarks never break.

*(Alternative: You can also assign a manual Static IP inside Windows Network Settings, macOS Network → TCP/IP, or Linux NetworkManager using an address outside the router's automatic DHCP pool.)*

---

## 5. Keeping the Host Computer Awake

If the host computer goes into **Sleep / Hibernate** mode after 15 minutes of idle time, other computers in the building will lose access until someone wiggles the host's mouse.

You can let the **monitor screen turn off** to save power while keeping the computer itself awake during open hours:

- **Windows 10 / 11:** Open **Settings → System → Power & battery → Screen and sleep**. Set *"When plugged in, turn off my screen after"* to `15 minutes`, and set *"When plugged in, put my device to sleep after"* to **Never**.
- **macOS:** Open **System Settings → Energy Saver** (or **Battery → Options** on MacBooks) and turn **ON** *"Prevent automatic sleeping when the display is off"*.
- **Linux (GNOME / Ubuntu):** Open **Settings → Power → Power Saving** and set **Automatic Suspend** to **Off** when plugged in.

---

## 6. Running Automatically on Login or as a Background Service

So nobody has to open a terminal window after restarting the host computer, configure the app to launch automatically:

### Windows (Task Scheduler — runs automatically at boot)
1. Open **Task Scheduler** and click **Create Basic Task…**
2. Name it `Collections Database`, choose trigger **When the computer starts** (or **When I log on**).
3. Action: **Start a program**:
   - **Program/script:** `C:\Path\To\Collections_Database\.venv\Scripts\pythonw.exe`
   - **Add arguments:** `run.py --no-browser`
   - **Start in:** `C:\Path\To\Collections_Database`
4. Finish and check *"Open the Properties dialog"* → check *"Allow task to be run on demand"*.

### macOS (`launchd` LaunchAgent — runs on login)
Save the following file as `~/Library/LaunchAgents/org.collections.database.plist` (updating `/Users/museum/Collections_Database` to your folder path):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>org.collections.database</string>
  <key>WorkingDirectory</key>
  <string>/Users/museum/Collections_Database</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/museum/Collections_Database/.venv/bin/python</string>
    <string>run.py</string>
    <string>--no-browser</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
</dict>
</plist>
```

Then activate it in Terminal:
```bash
launchctl load ~/Library/LaunchAgents/org.collections.database.plist
```

### Linux (`systemd` background service — runs at boot)
Save `/etc/systemd/system/collections-db.service` (updating `User=` and paths to match your setup):

```ini
[Unit]
Description=Collections Database Web Server
After=network.target

[Service]
Type=simple
User=museum
WorkingDirectory=/home/museum/Collections_Database
ExecStart=/home/museum/Collections_Database/.venv/bin/python run.py --no-browser
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

Enable and start the service:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now collections-db.service
```

---

## 7. Plain HTTP vs. Optional HTTPS Mode

- **Plain HTTP (Default):** Recommended for trusted private office wired/WPA2/WPA3 networks. Requires zero browser certificate setup.
- **Optional HTTPS Mode:** Under **Settings → General**, checking **Enable local HTTPS encryption** generates a local 2048-bit self-signed TLS certificate (`data/certs/cert.pem`) and marks login cookies `Secure`.
  - **The Browser-Warning Tradeoff:** Public certificate authorities (like Let's Encrypt) only issue certificates to public internet domain names—not private offline LAN addresses like `192.168.1.50`. Therefore, the first time each browser opens `https://192.168.1.50:8000`, Chrome/Edge/Firefox/Safari will show a warning screen (*"Your connection is not private"* or *"Warning: Potential Security Risk Ahead"*).
  - **How to verify safely:** Compare the certificate's SHA-256 fingerprint in the browser's certificate viewer against the **SHA-256 prefix** displayed under **Settings → General**, then click **Advanced → Proceed** once on each staff computer.

---

## 8. Reaching the Collection Remotely (Use Tailscale — Never Port-Forward)

> **Important Security Rule:** **Never** configure "Port Forwarding" or "DMZ" on your office router to expose port `8000` to the public internet. Exposing any local administrative database directly to the public internet invites automated bot scans.

If a curator or registrar needs to check records from home, an off-site storage facility, or a travelling loan venue, use **Tailscale** (free for small teams, or your institution's existing WireGuard VPN):

1. Install **Tailscale** (`tailscale.com`) on the host computer and on the authorized staff laptop/tablet, signed into your institution's private Tailscale tailnet.
2. Enable **"Allow other computers on this network"** in **Settings → General** (or bind `--host` to the host's `100.x.y.z` Tailscale IP if you *only* want Tailscale devices to connect).
3. Authorized devices signed into your private VPN can open `http://<host-tailscale-ip>:8000` securely from anywhere with end-to-end WireGuard encryption—while the database remains completely invisible to the public internet.

---

## 9. Backups and Tested Restore Procedure

### How Backups Work
- Every backup creates **one self-contained `.zip` archive** containing:
  1. `collections.db` — a transactionally consistent snapshot of your entire SQLite database (including hidden features like Exhibitions or Loans even when turned off).
  2. `media/` — every uploaded object photo, thumbnail, and attached PDF/Word document.
  3. `manifest.json` — SHA-256 cryptographic checksums for every file in the archive.
- **Automatic scheduled backups** (`Every day` or `Every week` in **Settings → Backup & restore**) save timestamped archives to your configured backup folder and automatically prune older archives beyond your retention count (default: keep latest `14`).
- **Off-computer rule:** At least once a month (or configure your `Backup destination folder` directly to a mounted NAS/external drive), copy the latest `.zip` archive onto a **separate USB flash drive or network share** so your collection survives even if the host computer's hard drive fails.

### Restoring from a Backup (In the Browser)
1. Sign in as an **Administrator** and open **Settings → Backup & restore**.
2. Scroll to **Restore from backup archive**.
3. Choose your `.zip` backup file, type `RESTORE` in the confirmation box, and click **Validate & restore backup**.
4. Before touching your live data, the app verifies every SHA-256 checksum and SQLite's `PRAGMA integrity_check`, automatically saves a safety snapshot of your current data (`collections_safety_pre_restore_*.zip`), and then atomically restores your database and media files.

### Disaster Recovery on a Brand-New Computer
If your old host computer dies completely:
1. Install the Collections Database on a new computer (Section 1 above), but do **not** start `run.py` yet (or complete first-run setup and immediately use the browser restore steps above).
2. Alternatively, unzip your backup `.zip` archive and copy `collections.db` and the `media/` folder directly into the new computer's `data/` folder, then start `run.py`. Everything—users, objects, photos, documents, lists, exhibitions, loans, and history—returns immediately.

---

## 10. Short Troubleshooting Checklist

| Symptom | Likely Cause & Quick Fix |
| :--- | :--- |
| **"This site can't be reached" on a colleague's computer, even though it works on the host** | 1. **Guest Wi-Fi / Wrong network:** Confirm both computers are on the *same* main office network—Guest Wi-Fi networks isolate devices from talking to each other.<br>2. **LAN sharing off:** Check **Settings → General** → ensure *"Allow other computers on this network"* is checked **and** `run.py` was restarted afterward.<br>3. **Firewall / Windows "Public" network profile:** Allow `Shoebox.exe` / `python.exe` on **Private** and **Domain** networks (see Section 3). If Windows marked your office Wi-Fi or Ethernet as a **Public** network, switch its profile to **Private** under **Windows Settings → Network & internet → Properties**.<br>4. **IP changed:** Check **Settings → General** on the host computer to see if the router assigned a new LAN IP (see Section 4 to lock it). |
| **Colleagues lose connection halfway through the afternoon** | The host computer went to **Sleep**, or someone closed the terminal window running `run.py`. Set Sleep to **Never** when plugged in (Section 5) and configure automatic background startup (Section 6). |
| **Yellow banner: *"Server unreachable — reconnecting…"* appears at the top** | Your Wi-Fi dropped briefly or the host computer restarted. **Do not close your browser tab**—your unsaved edits remain on the page, and the banner disappears automatically as soon as the connection returns. |
| **"Host is not in the configured allowed hosts list" (`400`)** | An administrator entered specific IPs/hostnames in **Allowed hosts / origins** under **Settings → General**, and you connected via a different address. Sign in on the host computer at `http://127.0.0.1:8000/settings` (`127.0.0.1` is always allowed) and update or clear the field. |
| **A staff member forgot their password** | Any Administrator can open **Settings → Users & permissions** and click **Reset password** next to that account. |
