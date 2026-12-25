<p align="center">
  <img src="docs/images/hero-banner.png" alt="EZPlug for OrcaSlicer by TH3D Studio" width="100%" />
</p>

<p align="center">
  <a href="https://github.com/th3dstudio/OrcaSlicer-EZPlug/releases/latest">
    <img src="https://img.shields.io/github/v/release/th3dstudio/OrcaSlicer-EZPlug?style=for-the-badge&color=00AE42&labelColor=16181D&label=Release" alt="Latest Release" />
  </a>
  <img src="https://img.shields.io/badge/OrcaSlicer-2.5%2B-00B4D8?style=for-the-badge&labelColor=16181D" alt="OrcaSlicer 2.5+" />
  <img src="https://img.shields.io/badge/Printers-Klipper%20%26%20OctoPrint-00AE42?style=for-the-badge&labelColor=16181D" alt="Works with Klipper and OctoPrint" />
  <img src="https://img.shields.io/badge/Plugs-TH3D%20EZPlug%20%26%20Smart%20Plugs-00B4D8?style=for-the-badge&labelColor=16181D" alt="TH3D EZPlug and Smart Plugs" />
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/License-MIT-9AA4B2?style=for-the-badge&labelColor=16181D" alt="MIT License" />
  </a>
</p>

<p align="center">
  <strong>Turn your printer on and off right inside OrcaSlicer — with automatic wake-up before prints, hotend safety warnings, and a friendly 3-step setup.</strong>
</p>

<p align="center">
  <a href="#what-it-does">What It Does</a> •
  <a href="#how-it-works">How It Works</a> •
  <a href="#built-in-safety">Built-In Safety</a> •
  <a href="#quick-setup">Quick Setup</a> •
  <a href="#updates--help">Updates &amp; Help</a>
</p>

<p align="center">
  <img src="docs/images/ui-showcase.png" alt="Printer Power Side Panel and 3-Step Setup Wizard" width="100%" />
</p>

---

<a id="what-it-does"></a>
<p align="center">
  <img src="docs/images/header-features.png" alt="What It Does" width="100%" />
</p>

| Feature | How It Helps |
| :--- | :--- |
| **Simple Power Card** | Lives right inside the **Prepare** and **Preview** tabs and automatically follows whichever printer you have selected — showing clear **ON / OFF** status and power draw in watts. |
| **Guided 3-Step Setup** | Finds your **TH3D EZPlug** (or any compatible smart plug) on your home Wi-Fi in seconds. No IP addresses or networking jargon required. |
| **Auto Wake-Up on Print** | Forgot to turn your printer on? Just click **Print**. The plugin powers it on, waits safely until it's ready, sends your file, and lets you decide what's next. |
| **Built-In Safety Warnings** | Turning a plug **OFF** always double-checks your printer first — warning you if a print is running or the nozzle is still hot (above 50°C). |
| **Works Automatically** | Supports both **Klipper (Mainsail / Fluidd)** and **OctoPrint** automatically using the printer settings you already have in OrcaSlicer. |
| **Easy Updates** | Quietly checks **TH3D Studio** for new releases and lets you update in one click (with optional automatic updates). |

---

<a id="how-it-works"></a>
<p align="center">
  <img src="docs/images/header-workflow.png" alt="How It Works" width="100%" />
</p>

<p align="center">
  <img src="docs/images/how-it-works.png" alt="Four-step auto power-on print flow" width="100%" />
</p>

When you hit **Print** (or **Send**) and your printer is powered off:

1. **Click Print** — Works even when your printer is completely turned off.
2. **Auto Power On** — Turns on the linked **TH3D EZPlug** automatically.
3. **Waits Until Ready** — Checks every **15 seconds** until your printer finishes starting up (you can cancel anytime).
4. **You Choose Next** — Once the file is safely transferred, pick what happens:

| Choice | What Happens |
| :--- | :--- |
| **Start Printing Now** | Begins your print right away and moves to OrcaSlicer's **Device** screen. |
| **Open Printer Screen** | Keeps the file saved on your printer and takes you straight to the **Device** tab to start manually. |
| **Done** | Leaves the file saved on your printer without starting it yet. |

> [!TIP]
> When your printer is **already turned on**, the popup includes a handy **"Start right away next time when my printer is already on"** checkbox so you can skip the extra click whenever you want.

---

<a id="built-in-safety"></a>
<p align="center">
  <img src="docs/images/header-safety.png" alt="Built-In Safety" width="100%" />
</p>

> [!WARNING]
> **Power-Off Safety Checks**
> Turning a plug **ON** is instant, but clicking **Turn Off** *always* asks you to confirm first:
> - **Active Print Guard:** Warns loudly if your printer is currently printing or paused so you never accidentally kill a print.
> - **Hot Nozzle Warning:** Alerts you if the nozzle is still above **50°C** — cutting power stops the cooling fan and can cause a clog.
> - **Offline Check:** Even if your printer can't be reached right now, it still asks before cutting power.

> [!NOTE]
> **Never Cuts Power During Startup**
> If your printer takes longer than expected to boot (default **3 minutes**) or reports a startup problem, **power is always left ON** so your printer controller isn't abruptly interrupted. You get a simple choice to **Keep Waiting** or **Cancel (Leave Power On)**.

---

<a id="quick-setup"></a>
<p align="center">
  <img src="docs/images/header-setup.png" alt="Quick Setup" width="100%" />
</p>

### What You Need

| Item | Requirement |
| :--- | :--- |
| **Slicer** | OrcaSlicer **2.5.0** or newer |
| **Smart Plug** | **TH3D Studio EZPlug** (or any compatible Tasmota plug) on the same Wi-Fi |
| **Printer** | Networked **Klipper** (Mainsail / Fluidd) or **OctoPrint** printer already added to OrcaSlicer |

### Install in 4 Easy Steps

1. Download **`th3d_ezplug.py`** from the [**Latest Release**](https://github.com/th3dstudio/OrcaSlicer-EZPlug/releases/latest).
2. In OrcaSlicer, open **File → Plugins** and add `th3d_ezplug.py`.
3. Turn on the two OrcaSlicer settings below:

> [!IMPORTANT]
> **Two One-Time OrcaSlicer Settings**
> 1. **Enable Printer Agents:** Go to **Preferences → Developer → Experimental Features** and turn on **Use printer agents instead of print hosts**. Then choose **EZPlug for OrcaSlicer** in your printer's connection settings.
> 2. **Allow Plug Discovery:** Go to **File → Plugins → EZPlug for OrcaSlicer → Permissions** and turn on **Full Access** so the plugin can find plugs on your home Wi-Fi and check your printer's safety status.

4. Click **Setup** on the **Printer Power** card inside **Prepare** or **Preview** and follow the 3-step wizard:
   - **Step 1:** Click **Find My Plugs** and pick your **TH3D EZPlug**.
   - **Step 2:** Choose the matching printer from the dropdown and click **Link Plug**.
   - **Step 3:** You're all set!

---

<a id="updates--help"></a>
<p align="center">
  <img src="docs/images/header-updates.png" alt="Updates and Help" width="100%" />
</p>

When a new version is released on GitHub, a friendly **Update ready** button appears right on the **Printer Power** card. Every update is checked silently behind the scenes before it installs — just restart OrcaSlicer when you're ready to use it.

You can also turn on **automatic background updates**, add a plug password, or adjust wait times anytime inside **Setup → More Options**.

<details>
<summary><strong>Quick Fixes (Troubleshooting)</strong></summary>

<br />

- **Find My Plugs says it needs permission** — Open **File → Plugins → EZPlug for OrcaSlicer → Permissions** and turn on **Full Access**, then try again.
- **My plug says "Password needed"** — Open **Setup → More Options**, enter your plug's username and password, and click **Save Options**.
- **My plug doesn't show up automatically** — Make sure your computer and plug are on the same home Wi-Fi, or click *"Plug not showing up? Enter address manually"* in Step 1.
- **The Device tab doesn't show my printer screen** — Check that your printer's web address is filled in inside its OrcaSlicer printer profile.
- **Need to start a print right away when the printer is already on?** — Open **Setup → My Plugs** and toggle **Always Ask / Auto-start: On**, or check the box on the popup next time you print.

</details>

<details>
<summary><strong>For Developers (Tests &amp; Releases)</strong></summary>

<br />

`th3d_ezplug.py` is a single drop-in Python 3.12+ file with zero external dependencies (standard library only).

Run syntax checks and the automated mock-server test suite (tests Klipper, OctoPrint, smart plugs, safety prompts, and verified updates):

```powershell
python -m py_compile th3d_ezplug.py
python -m unittest discover -s tests -v
```

To cut a new release:
1. Bump `version` in the header comment and `PLUGIN_VERSION` in `th3d_ezplug.py`.
2. Create `th3d_ezplug.py.sha256` alongside `th3d_ezplug.py`:
   ```powershell
   $hash = (Get-FileHash -Algorithm SHA256 th3d_ezplug.py).Hash.ToLower()
   "$hash  th3d_ezplug.py" | Set-Content -Encoding ascii -NoNewline th3d_ezplug.py.sha256
   ```
3. Publish GitHub Release `vX.Y.Z` attaching both `th3d_ezplug.py` and `th3d_ezplug.py.sha256`.

</details>

---

<p align="center">
  Made with care by <strong>TH3D Studio</strong> • Released under the <a href="LICENSE">MIT License</a>
</p>
