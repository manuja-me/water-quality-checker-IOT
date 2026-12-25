# AGENTS.md

Local development, pre-commit hooks, and verification commands for `water-quality-checker-IOT`.

## Local Checks and Pre-Commit Hooks

This repository uses [Lefthook](https://github.com/evilmartians/lefthook) and [Ruff](https://docs.astral.sh/ruff/) for Python linting and formatting. Node.js is not required.

```bash
uv tool install lefthook
uv tool install ruff
lefthook install
lefthook run pre-commit
```

## Python Environment

Install all pinned Python dependencies (dashboard + proposal PDF generator):

```bash
pip install -r requirements.txt
```

To install only the dashboard dependencies (as documented in `README.md`):

```bash
cd dashboard && pip install -r requirements.txt
```

## Python Verification Commands (CI Parity)

Run these commands from the repository root:

```bash
# 1. Syntax check all Python scripts
python3 -m py_compile \
  dashboard/app.py \
  simulation/calibration_models.py \
  generate_proposal_pdf.py

# 2. Run calibration model simulation
python3 simulation/calibration_models.py

# 3. Strict linting and format check with Ruff
ruff check .
ruff format --check .
```

To auto-format Python files locally:

```bash
ruff format .
```

## ESP32 Firmware Verification (`arduino-cli`)

Install the pinned ESP32 Arduino core and required libraries (matching `.github/workflows/ci.yml`):

```bash
arduino-cli config init --overwrite
arduino-cli config add board_manager.additional_urls \
  https://espressif.github.io/arduino-esp32/package_esp32_index.json
arduino-cli core update-index
arduino-cli core install esp32:esp32@3.3.13
arduino-cli lib install \
  "Adafruit GFX Library@2.0.1" \
  "Adafruit SSD1306@2.5.18" \
  "OneWire@2.3.8" \
  "DallasTemperature@4.1.0"
```

Compile the ESP32 firmware sketch from the repository root:

```bash
arduino-cli compile --fqbn esp32:esp32:esp32 firmware/aquacheck_esp32
```
