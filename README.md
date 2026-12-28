# 🔥 Drive Torture

**CREATED FULLY USING CLAUDE OPUS 5.5**
> **Run a destructive 24/7 burn-in, secure wipe and SMART evidence collector for failing hard drives, from a web UI. Built for a ZimaBoard running Ubuntu Server.**

Drive Torture repeatedly writes, reads back and verifies every sector of a hard drive. It also runs random-seek storms and SMART self-tests in an endless loop, so faults the drive already has show up in its SMART data and logs. It records before and after SMART results for every drive, sends Discord alerts, and picks up where it left off after a reboot or power cut.

> [!CAUTION]
> **Torture test, Quick wipe and Full wipe permanently destroy all data on the selected drive.** Only use it on drives whose data you no longer need.

<!-- Add a screenshot: docs/screenshot.png -->
![Web UI](docs/screenshot.png)

---

## Contents
- [Features](#features)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [systemd services](#systemd-services)
- [Using the web UI](#using-the-web-ui)
- [Discord notifications](#discord-notifications)
- [SMART history and RMA evidence](#smart-history-and-rma-evidence)
- [Resuming after a power cut](#resuming-after-a-power-cut)
- [Safety](#safety)
- [Files and folders](#files-and-folders)
- [Everyday commands](#everyday-commands)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)
- [Disclaimer](#disclaimer)
- [License](#license)

---

## Features

- **Torture test**: endless cycles of full-disk pattern writes and verifies, random-seek storms and SMART extended self-tests
- **Quick wipe**: erases partition tables and filesystems in seconds
- **Full wipe**: writes zeros to every sector, verifies them, then saves a SMART report
- **Job queue**: e.g. Full wipe → Torture test, run back to back automatically
- **Finds drives automatically**: no serial numbers to enter, and drives with bad SMART values get a ⚠ tag
- **Clears old ZFS, RAID and LVM data**: leftover pool or array labels are erased as the first step of each job
- **Resumes after power loss**: saves its position every ~30 seconds and continues automatically after a reboot
- **Web UI** showing the current task, current drive, time taken so far, I/O error counts, live SMART values and the connected drives
- **SMART history**: before and current/after readings for every drive ever seen, with date, time, serial number and how the numbers changed over time
- **Plain-text before/after report** of every drive, ready to attach to a warranty claim
- **Discord alerts**: power cuts, drive disconnects, I/O errors, SMART failures, stalls, finished jobs and regular summaries
- **Safety locks**: never touches the system disk or eMMC, mounted drives, drives in `/etc/fstab`, or active RAID, LVM or ZFS
- **Python 3 standard library only**, nothing to `pip install`

---

## How it works

### Job types

| Job | Steps | Runs for |
|---|---|---|
| **Torture test** | 1. Erase old partition table and ZFS/RAID/LVM signatures<br>2. Save a SMART report<br>3–12. Write and verify the whole disk with `0x55`, `0xAA`, `0xFF`, `0x00` and a random pattern<br>13. Random-seek storm, read + write (30 min by default)<br>14. SMART extended self-test<br>Then starts the next cycle | **Until you press Stop** |
| **Quick wipe** | 1. Erase signatures<br>2. Zero the first and last 64 MiB | Seconds |
| **Full wipe** | 1. Erase signatures<br>2. Write zeros to every sector<br>3. Verify every sector reads back as zero<br>4. Save a SMART report | ~2 full-disk passes |

- **All I/O bypasses the page cache** (`O_DIRECT`), so every byte really goes to the platters.
- **The drive is opened in exclusive mode** (`O_EXCL`), so nothing can mount it while a job runs.
- **Errors never stop a job.** Every read error, write error and verify mismatch is counted and logged with its byte offset, then the job carries on.

### Rough timing

At around 150 MB/s, one full pass over a 4 TB drive takes about 7–8 hours, so one torture cycle takes about 3 days. A failing drive is often **much** slower, because Linux retries every bad sector.

---

## Requirements

| | |
|---|---|
| Hardware | ZimaBoard, or any x86/ARM Linux box with SATA ports |
| OS | Ubuntu Server 22.04 / 24.04 (any systemd distro should work) |
| Software | `python3` (3.8+), `smartmontools`, `util-linux` (`lsblk`, `wipefs`, `blockdev`) |
| Optional | `zfsutils-linux`, for `zpool labelclear` (labels are also zeroed without it) |
| Optional | A Discord webhook for notifications |

> [!TIP]
> Connect drives by SATA, not USB. Many USB adapters hide the serial number or SMART data, and drives without a unique serial are locked for safety.

---

## Installation

### 1. Make the board power on after a power cut
In the BIOS (press **DEL** at boot), find **Chipset → PCH-IO Configuration → State After G3** and set it to **S0 State**. Without this, the software can't resume after a power cut, because the board stays off.

### 2. Install the dependencies
```bash
sudo apt update
sudo apt install -y python3 smartmontools
```

### 3. Copy the files
```bash
git clone https://github.com/YOUR-USERNAME/drive-torture.git
cd drive-torture
sudo mkdir -p /opt/drive-torture
sudo cp drive_torture.py notifier.py /opt/drive-torture/
sudo cp config.example.json /opt/drive-torture/config.json
sudo chmod 600 /opt/drive-torture/config.json
```

### 4. Configure
```bash
sudo nano /opt/drive-torture/config.json
```
Set a `password`, and if you want notifications, a `discord_webhook`. See [Configuration](#configuration) for every option.

### 5. Free the drives you want to test
Unmount them, and remove any lines for them from `/etc/fstab`. If they're left there, Ubuntu can hang at boot once the drives are wiped.
```bash
lsblk -o NAME,SIZE,MODEL,SERIAL,MOUNTPOINT,FSTYPE
sudo umount /dev/sdX1                   # if mounted
sudo cp /etc/fstab /etc/fstab.backup
sudo nano /etc/fstab                    # comment out lines for those drives
sudo systemctl daemon-reload && sudo mount -a
```

### 6. Check that everything is detected
```bash
sudo python3 /opt/drive-torture/drive_torture.py --list
sudo python3 /opt/drive-torture/notifier.py --test      # posts a test message to Discord
```
The drives you want to test should show **AVAILABLE**, and the system disk should show a lock reason.

### 7. Install the services
See [systemd services](#systemd-services) for the full unit files and what each setting does.
```bash
sudo cp systemd/drive-torture.service systemd/drive-torture-notify.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now drive-torture drive-torture-notify
```

### 8. Open the web UI
`http://<board-ip>:8088`

If `ufw` is on, allow the web UI from your local network only:
```bash
sudo ufw allow from 192.168.0.0/16 to any port 8088 proto tcp
```

---

## Configuration

`/opt/drive-torture/config.json` (if the file doesn't exist, it's created on first start with a random password):

```json
{
  "port": 8088,
  "password": "change-me",
  "seek_minutes": 30,
  "run_smart_long": true,
  "auto_arm_smart_failing": false,
  "quick_wipe_mib": 64,

  "discord_webhook": "",
  "discord_mention": "",
  "notify_ui_url": "",
  "notify_each_step": true,
  "notify_summary_hours": 12,
  "notify_stall_minutes": 15,
  "notify_temp_c": 55,
  "notify_poll_seconds": 15
}
```

| Key | Default | Description |
|---|---|---|
| `port` | `8088` | Web UI port |
| `password` | random | Needed for every action in the web UI |
| `seek_minutes` | `30` | Length of the random-seek storm in each torture cycle |
| `run_smart_long` | `true` | Run a SMART extended self-test in each torture cycle |
| `auto_arm_smart_failing` | `false` | ⚠ Automatically start a Torture test on newly connected drives with bad SMART values. **Leave this off unless the board is only used for testing drives.** |
| `quick_wipe_mib` | `64` | How much Quick wipe zeroes at each end of the disk |
| `discord_webhook` | `""` | Discord webhook URL. Leave empty to disable the notifier. |
| `discord_mention` | `""` | Who to @mention on important alerts, e.g. `<@123456789012345678>` (user) or `<@&ROLEID>` (role) |
| `notify_ui_url` | `""` | Makes each Discord message title a link to the web UI |
| `notify_each_step` | `true` | Post a message when each step finishes (~14 per torture cycle) |
| `notify_summary_hours` | `12` | How often to post a status summary. `0` turns it off. |
| `notify_stall_minutes` | `15` | Alert if progress stays stuck this long. `0` turns it off. |
| `notify_temp_c` | `55` | Temperature alert threshold in °C |
| `notify_poll_seconds` | `15` | How often the notifier checks the status |

After editing, restart: `sudo systemctl restart drive-torture drive-torture-notify`

---

## systemd services

Drive Torture runs as two services: the main program, and the Discord notifier as a separate service. Both start on boot and restart automatically if they crash. The unit files are in the `systemd/` folder of this repo. Copy them to `/etc/systemd/system/`.

### `drive-torture.service`

Main service: jobs, web UI and SMART history.

```ini
[Unit]
Description=Drive Torture (destructive HDD burn-in)
After=local-fs.target network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 /opt/drive-torture/drive_torture.py
WorkingDirectory=/opt/drive-torture
Restart=always
RestartSec=10
TimeoutStopSec=60
User=root

[Install]
WantedBy=multi-user.target
```

### `drive-torture-notify.service`

Discord notifier. Optional: only needed if `discord_webhook` is set.

```ini
[Unit]
Description=Drive Torture Discord notifier
After=network-online.target drive-torture.service
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 /opt/drive-torture/notifier.py
WorkingDirectory=/opt/drive-torture
Restart=always
RestartSec=15
User=root

[Install]
WantedBy=multi-user.target
```

| Setting | Value | Why |
|---|---|---|
| `After=local-fs.target` | main | Waits for local filesystems, so `/opt/drive-torture` and its state files are available before a job resumes |
| `After=network-online.target` / `Wants=` | both | The web UI and Discord need the network. `Wants=` makes systemd wait for it but still start if the network is down. |
| `After=drive-torture.service` | notifier | Starts the notifier after the main service, so its first status check usually succeeds |
| `ExecStart` | both | Absolute paths to Python and the program. Change them if you install somewhere other than `/opt/drive-torture`. |
| `WorkingDirectory` | both | Folder where `config.json`, `state.json`, `smart_history.json` and `logs/` are kept |
| `Restart=always` | both | Restarts after a crash, an error or a kill, so a torture test never stays stopped |
| `RestartSec` | 10 s / 15 s | Pause before restarting, so a fault can't cause a fast restart loop |
| `TimeoutStopSec=60` | main | On shutdown, allows up to 60 s for running jobs to stop and progress to be saved before the process is killed |
| `User=root` | both | Needed for raw disk access (`/dev/sdX`) and `smartctl` |
| `WantedBy=multi-user.target` | both | Starts on a normal boot once `enable` has been run |

### Install / enable

```bash
sudo cp systemd/drive-torture.service systemd/drive-torture-notify.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now drive-torture drive-torture-notify
```

Not using Discord? Enable only the main service:
```bash
sudo systemctl enable --now drive-torture
```

### Managing the services

| What | Command |
|---|---|
| Status of both | `sudo systemctl status drive-torture drive-torture-notify --no-pager` |
| Live logs | `journalctl -u drive-torture -f` · `journalctl -u drive-torture-notify -f` |
| Logs since the last boot | `journalctl -u drive-torture -b` |
| Restart after editing the config | `sudo systemctl restart drive-torture drive-torture-notify` |
| Restart only the notifier (jobs keep running) | `sudo systemctl restart drive-torture-notify` |
| Stop (jobs resume from their checkpoint on next start) | `sudo systemctl stop drive-torture` |
| Turn off start on boot | `sudo systemctl disable drive-torture drive-torture-notify` |
| Check if they start on boot | `systemctl is-enabled drive-torture drive-torture-notify` |

> [!NOTE]
> **Stopping or restarting the main service doesn't cancel jobs.** It saves progress and exits, and every job continues from its last checkpoint on the next start. To actually end a job, press **Stop** in the web UI.

> [!TIP]
> **Installing somewhere else?** If you change the install folder, update both `ExecStart` and `WorkingDirectory` in each unit file. Then run `sudo systemctl daemon-reload` and restart.

---

## Using the web UI

1. Under **Drives connected right now**, find the drive. Failing drives get a ⚠ *looks like a failing drive* tag.
2. Click **Torture test**, **Quick wipe**, **Full wipe** or **Full wipe → Torture test**.
3. Type the **last 4 characters of the drive's serial number**, then the password. The browser remembers the password after that.

Each active drive gets its own panel with:
- **Current Drive**: model, device, serial number, size and status
- **Current Task**: job name, cycle number, step number and a progress bar with speed
- **Time on this task** and **time on this drive**
- **I/O error counts** (read / write / verify) and **live SMART values**
- The last 5 finished steps, with how long each took and how many errors it had
- **Stop**, **+ Queue Torture test / Full wipe** and **Clear queue** buttons

**Time taken so far** at the top is the total time any job has been running.

### Drive status

| Status | Meaning |
|---|---|
| `running` | Working normally |
| `missing` | The drive dropped off. The job resumes automatically when it comes back. |
| `blocked` | The drive is now unsafe to touch (e.g. it was mounted). The job waits. |
| `error` | Unexpected error. It retries every 30 seconds. |
| `done` | Job finished and nothing is queued |

---

## Discord notifications

`notifier.py` is a separate service. It reads the web UI's status every 15 seconds and posts to Discord when something changes. Running separately means it can also tell you if the main service crashes.

🔔 means it also @mentions you (`discord_mention`).

| Alert | |
|---|---|
| ⚡ Board back after an **unexpected shutdown** (power cut), with the list of resuming jobs | 🔔 |
| 🔌 Drive disconnected / 🔁 back and resuming / 📶 keeps dropping off | 🔔 |
| 🧊 No progress for 15 minutes (drive may be hung) | 🔔 |
| ❗ First I/O error, then again at 10, 100, 1000… | 🔔 |
| 💀 SMART health changed to **FAILED** | 🔔 |
| 🛑 Drive Torture service not responding | 🔔 |
| 📈 SMART bad-sector counts went up · 🌡 drive running hot | |
| ▶ Job started · ✔ step finished · 🔄 cycle complete · ✅ job finished (and the next queued job) · ⏹ stopped | |
| 💽 New drive connected (with a ⚠ warning if SMART looks bad) | |
| 📊 Status summary every 12 hours | |

If the network is down, messages wait in a queue and are sent once it's back, slowing down if Discord rate-limits them.

---

## SMART history and RMA evidence

The **SMART history** section in the web UI keeps a permanent record of **every drive the tool has ever seen**, connected or not:

- **Before**: the first SMART reading, with date and time
- **Current / After**: the latest reading. Once the drive is disconnected, its last reading is kept permanently.
- **Change**: e.g. `+1,204` reallocated sectors, shown in red when a bad-sector count went up
- **Changes over time**: a dated row every time a bad-sector count, the health status or the self-test result changes
- Links to the full `smartctl -x` reports. Each one has the serial number, date/time and device at the top.

The plain-text report for all drives is at:
```
http://<board-ip>:8088/smart-report.txt
```

### Suggested RMA workflow
1. Run the Torture test until the SMART values or I/O errors clearly show the fault.
2. **Stop**, then run a **Full wipe** so none of your data leaves the house.
3. Copy the evidence to your PC:
   ```bash
   sudo chmod -R a+r /opt/drive-torture/logs
   scp -r user@<board-ip>:/opt/drive-torture/logs ./drive-evidence
   ```
4. Run the manufacturer's diagnostic (**SeaTools** for Seagate, **WD Dashboard** for WD) to get a fail code. Most warranty claims need one.
5. Submit the claim with the fail code, and attach the SMART reports if they ask.

---

## Resuming after a power cut

- **Progress** (`state.json`) is saved to disk about every 15–30 seconds, using write-to-temp, `fsync` and an atomic rename, so a power cut can't corrupt it.
- **Drives are tracked by serial number**, not device name, so it's fine if `/dev/sdb` becomes `/dev/sdc` after a reboot.
- **After a reboot, each job continues at its last checkpoint.** At most ~30 seconds of work is repeated.
- **The random pattern is reproducible** (seeded by serial number and cycle), so a verify pass can resume after a reboot.
- **Queued jobs survive reboots too.**
- **The notifier can tell a clean reboot from a power cut** by a marker file it writes on normal shutdown.

---

## Safety

**A drive is locked 🔒 and cannot be selected if it:**
- is the built-in eMMC (system disk)
- has a mounted partition, or is listed in `/etc/fstab`
- is held by an **active** RAID, LVM or device-mapper device, or an imported ZFS pool
- is read-only, too small, or reports no serial number (or the same serial as another drive)

**And:**
- Every destructive action needs the password **and** the last 4 characters of the drive's serial number.
- The server checks again that the drive is safe immediately before starting a job, and again before every step.
- **Leftover** ZFS, RAID or LVM signatures (e.g. from an old TrueNAS pool) do **not** lock a drive. They're erased when you start a job. **Make sure such a drive isn't still needed by a pool on another machine.**
- With `auto_arm_smart_failing` off (the default), nothing runs until you click a button.

> [!WARNING]
> The web UI uses plain HTTP with a simple password. Use it on your local network only, and **never forward the port to the internet.**

### Limits of wiping
**Reallocated sectors** (shown as SMART 5) are taken out of use by the drive's firmware and can't be reached through normal I/O. They may still hold fragments of old data. A Full wipe is fine for normal personal data, but for highly sensitive data, consider the drive's built-in ATA Secure Erase or physical destruction.

---

## Files and folders

```
drive-torture/                 # this repository
├── drive_torture.py           # main service: jobs, web UI, SMART history
├── notifier.py                # Discord notifier service
├── config.example.json
├── systemd/
│   ├── drive-torture.service
│   └── drive-torture-notify.service
├── docs/screenshot.png
└── README.md

/opt/drive-torture/            # on the board, at runtime
├── config.json                # your settings (chmod 600, never commit it)
├── state.json                 # job progress and queues (used for resuming)
├── smart_history.json         # permanent before/after SMART history
└── logs/
    ├── events.log             # every event and I/O error, with offsets
    └── smart_*.txt            # full smartctl -x reports

/etc/systemd/system/           # on the board, after installing the services
├── drive-torture.service
└── drive-torture-notify.service
```

### HTTP endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/` | Web UI |
| GET | `/api/status` | Status of everything as JSON |
| GET | `/smart-report.txt` | Before/after report for all drives, as text |
| GET | `/reports/<file>` | One saved smartctl report |
| POST | `/api/action` | `torture`, `wipe_quick`, `wipe_full`, `stop`, `enqueue`, `clear_queue`, `forget` (password required) |

---

## Everyday commands

| What | Command |
|---|---|
| List drives and whether they can be selected | `sudo python3 /opt/drive-torture/drive_torture.py --list` |
| Live log | `journalctl -u drive-torture -f` |
| Notifier log | `journalctl -u drive-torture-notify -f` |
| Restart after editing config | `sudo systemctl restart drive-torture drive-torture-notify` |
| Full event history | `less /opt/drive-torture/logs/events.log` |
| Test Discord | `sudo python3 /opt/drive-torture/notifier.py --test` |
| Check a drive by hand | `sudo smartctl -a /dev/sdX` |

---

## Troubleshooting

| Problem | Fix |
|---|---|
| 🔒 *listed in /etc/fstab* | Comment out its line in `/etc/fstab`, then restart the service |
| 🔒 *mounted at …* | `sudo umount` that partition |
| 🔒 *ZFS pool is imported on this machine* | `sudo zpool export <poolname>` |
| 🔒 *active RAID / LVM* | `sudo mdadm --stop /dev/mdX` or `sudo vgchange -an <vg>` |
| 🔒 *no serial number* / *duplicate serial* | The USB adapter is hiding the info. Use a SATA port. |
| Drive not listed at all | Check its cables and power, then run `sudo dmesg \| grep -iE "ata\|sd[a-z]"` |
| Web UI won't load | `sudo systemctl status drive-torture`, then check the firewall |
| Service keeps restarting | `journalctl -u drive-torture -b` shows the error (often a typo in `config.json`) |
| No Discord messages | Run `notifier.py --test`. It explains the error (e.g. 404 means wrong webhook URL). |
| "Wrong password" | `sudo grep password /opt/drive-torture/config.json` |
| Board didn't power on after a power cut | Set the BIOS *State After G3* to S0 again |
| Services didn't start after a reboot | `systemctl is-enabled drive-torture drive-torture-notify` should say `enabled`. If not, run `sudo systemctl enable drive-torture drive-torture-notify`. |
| Ubuntu stuck in emergency mode | A wiped drive is still in `/etc/fstab`. Comment it out from the console and reboot. |
| Progress stuck, but time keeps counting | The drive is retrying a dying sector or has hung. Check `dmesg`. The SMART data is usually enough evidence by then. |

---

## FAQ

**Does plugging in a drive wipe it?**
No. Nothing runs until you click a button, unless you turned on `auto_arm_smart_failing`.

**Does the torture test wipe my data?**
Yes. The first step erases the partition table, and the first full write pass overwrites every sector. If you stop part-way through that pass, the part not yet written can still be recovered.

**Will it break a healthy drive?**
Not normally. It's a heavy but normal workload, similar to a long burn-in. It only speeds up faults a drive already has.

**What happens when a drive disconnects in the middle of a job?**
The job pauses with status `missing`, checks every 15 seconds, and resumes from its last checkpoint when the drive comes back.

**Does restarting the service or rebooting cancel a job?**
No. Jobs continue from their last checkpoint. Only the **Stop** button in the web UI ends a job.

**Can I run several drives at once?**
Yes. Each drive runs in its own thread.

---

## Disclaimer

This software permanently destroys data. It is provided as-is, with no warranty. You are responsible for choosing the right drive. Use it to diagnose and show real drive faults, and describe those faults honestly in any warranty claim.

## License

MIT, see [LICENSE](LICENSE).
