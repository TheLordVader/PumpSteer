# 🔥 PumpSteer – Smart Heat Pump Optimization

PumpSteer is a Home Assistant custom integration that optimizes your heat pump by dynamically adjusting the **virtual outdoor temperature**.

It uses PI control to manage comfort and can shift heating away from expensive hours. The cost outcome depends on the system and its recovery.

<a href="https://www.buymeacoffee.com/alvjo" target="_blank">
  <img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy Me A Coffee" style="height: 40px !important;width: 200px !important;">
</a>

---

## 📘 Documentation

Full documentation is available at **[johanalvedal.github.io/PumpSteer](https://johanalvedal.github.io/PumpSteer/)**

[Choosing an active output ceiling and summer threshold](docs/Configuration.md#maximum-simulated-outdoor-temperature)

### Fork candidate review

[3.7.0-beta.4 · Room observations and forward validation](docs/review/3.7.0-beta.4/README.md)

[3.7.0-beta.1 · Passive learning during ordinary heating and recovery](docs/review/3.7.0-beta.1/README.md)

[3.6.0-beta.12 · Independent response checks and safe dispatch](docs/review/3.6.0-beta.12/README.md)

[3.6.0-beta.11 · Control continuity and passive recovery checks](docs/review/3.6.0-beta.11/README.md)

[3.6.0-beta.3 · Upgrade continuity, thermal inputs and economic audit](docs/review/3.6.0-beta.3/README.md)

[3.6.0-beta.1 · Comfort bands, economic preheat and cleanup](docs/review/3.6.0-beta.1/README.md)

[3.5.0-beta.6 · Control memory validity](docs/review/3.5.0-beta.6/README.md)

[3.5.0-beta.5 · Extra zone alarms and safe upgrades](docs/review/3.5.0-beta.5/README.md)

[3.5.0-beta.4 · Elapsed time and clock transitions](docs/review/3.5.0-beta.4/README.md)

[3.5.0-beta.1 · Base and HEPS, direct upgrade and rollback](docs/review/3.5.0-beta.1/README.md)

[3.4.1-beta.19 · Restart continuity, HEPS and simpler operation](docs/review/3.4.1-beta.19/README.md)

[3.4.1-beta.11 · Zone alarms and report times](docs/review/3.4.1-beta.11/README.md)

[3.4.1-beta.10 · Temperature provenance](docs/review/3.4.1-beta.10/README.md)

[3.4.1-beta.9 · Five-minute weather refresh and gap recovery](docs/review/3.4.1-beta.9/README.md)

[3.4.1-beta.8 · Shared hourly weather and revision latency](docs/review/3.4.1-beta.8/README.md)

[3.4.1-beta.7 · Sparse reports, standby and passive power observations](docs/review/3.4.1-beta.7/README.md)

[3.4.1-beta.6 · Separate balance histories and disjoint forecast peers](docs/review/3.4.1-beta.6/README.md)

[3.4.1-beta.5 · Safety output, passive forecasts and balance scaling](docs/review/3.4.1-beta.5/README.md)

[3.4.1-beta.4 · Report freshness and learning history](docs/review/3.4.1-beta.4/README.md)

[3.4.1-beta.3 · Physical energy and tariff validity](docs/review/3.4.1-beta.3/README.md)

[3.4.1-beta.2 · Meter timing and horizon fixes](docs/review/3.4.1-beta.2/README.md)

[3.4.1-beta.1 · Passive recovery diagnostics and upgrade checks](docs/review/3.4.1-beta.1/README.md)

[3.4.0-rc.7 · Review guide, screenshots and remaining work](docs/review/3.4.0-rc.7/README.md)

[3.4.0-rc.6 · Independent review](docs/review/3.4.0-rc.6/README.md)

[3.4.0-rc.3 · Ohmigo recovery and live controls](docs/review/3.4.0-rc.3/README.md)

[3.4.0-rc.2 · Automatic Ohmigo resolution and focused review](docs/review/3.4.0-rc.2/README.md)

[3.4.0-rc.1 · Combined candidate and Antigravity review](docs/review/3.4.0-rc.1/README.md)

[Review 3.3.0-beta.6 – Sidebar settings and diagnostics](docs/review/3.3.0-beta.6/README.md)

[Review 3.3.0-beta.5 – Optional Ohmigo tenths](docs/review/3.3.0-beta.5/README.md)

[Review 3.3.0-beta.4 sensor contracts and configuration validation](docs/review/3.3.0-beta.4/README.md)

[Review 3.3.0-beta.3 and the outdoor sensor and Relay Guard fixes](docs/review/3.3.0-beta.3/README.md)

See how 3.3.0-beta.2 presents complementary heat in the indoor temperature card. [Candidate review and screenshots](docs/review/3.3.0-beta.2/README.md)

[Previous 3.2.0-beta.3 review](docs/review/3.2.0-beta.3/README.md)

### 🚀 Getting Started

[![Open your Home Assistant instance and open PumpSteer in HACS / the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=JohanAlvedal&repository=PumpSteer&category=integration)

PumpSteer installs from HACS (Home Assistant 2026.10 or older) or the built-in Marketplace (**Settings** → **Marketplace**, Home Assistant 2026.11 or newer).

* **[Installation Guide](https://johanalvedal.github.io/PumpSteer/INSTALLATION)** – Step-by-step setup and upgrade notes.
* **[Configuration](https://johanalvedal.github.io/PumpSteer/Configuration)** – Detailed explanation of all integration settings.
* **[Dashboard Setup](https://johanalvedal.github.io/PumpSteer/DASHBOARD)** – How to use the provided Lovelace templates.

### 🧠 Deep Dive
* **[System Architecture](https://johanalvedal.github.io/PumpSteer/ARCHITECTURE)** – How the PI-control and state machine works.
* **[Tuning Guide](https://johanalvedal.github.io/PumpSteer/TUNING)** – How to optimize Inertia and Aggressiveness for your home.
* **[Design Decisions](https://johanalvedal.github.io/PumpSteer/DECISIONS)** – The reasoning behind the control strategies.

### 🛠 Support & Future
* **[Troubleshooting](https://johanalvedal.github.io/PumpSteer/TROUBLESHOOTING)** – Common issues and how to fix them.
* **[Changelog](https://johanalvedal.github.io/PumpSteer/CHANGELOG)** – Version history and updates.
* **[Roadmap](https://johanalvedal.github.io/PumpSteer/ROADMAP)** – Planned features and future development.

---

## 🔧 How it works

PumpSteer calculates a **virtual outdoor temperature** based on electricity prices, indoor temperature, and weather forecasts.

It pushes this value to hardware (like an **Ohmigo** device) connected to your heat pump's outdoor sensor. The heat pump "sees" a different temperature and adjusts its performance accordingly — saving you money without needing complex Modbus or Cloud APIs.

---

## ⚠️ Disclaimer

You use this integration at your own risk. Heating is a critical system in your home. Incorrect settings may lead to discomfort or potential damage. Always monitor your system behavior closely after installation.

---

## 🔗 Links
- 📖 [Documentation](https://johanalvedal.github.io/PumpSteer/)
- 🐞 [Report a Bug / Feature Request](https://github.com/JohanAlvedal/PumpSteer/issues)
- 📝 License: AGPL-3.0
- © Johan Älvedal
