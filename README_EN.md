# OGScope - Electronic Polar Scope

An intelligent electronic polar scope system based on Raspberry Pi Zero 2W for precise polar alignment in astrophotography.

English | [中文](README.md)

## Contents

- [Hardware platform](#hardware-platform) and [features](#features)
- [Quick start](#quick-start): install, run, the web interface
- [Under an integrator](docs/contracts/subordinate-mode_EN.md): subordinate mode, in which an integrating service owns the network and the sensors and calls OGScope's Core REST API
- [Documentation index](docs/README_EN.md)
- [Development](#development) and [project structure](#project-structure)
- [License](#license)

## Hardware Platform

- **Main Controller**: Raspberry Pi Zero 2W
- **Operating System**: Raspberry Pi OS, or another Linux whose kernel drives the sensor through V4L2 (the default V4L2 RAW backend)
- **Camera**: a MIPI RAW sensor: IMX327, SC230AI or SC235HAI, found in the V4L2 media graph (the Picamera2 backend, `imx327_mipi`, is for the IMX327 only)
- **Display**: 2.4" SPI LCD
- **Communication**: WiFi wireless control

## Features

### Phase 1 - Basic Features (MVP)
- ✅ Real-time video preview
- ✅ Web remote control
- ✅ Basic polar alignment
- ✅ Camera parameter adjustment

### Phase 2 - Complete Features
- ⏳ SPI screen display
- ✅ Tetra3 automatic plate solving
- ✅ Realtime solve and debug console
- ⏳ Mobile app control
- ⏳ Calibration data management

### Phase 3 - Ecosystem Integration
- ⏳ INDI driver support
- ⏳ Mount control
- ⏳ Multi-device coordination

### Key Features

- 🔭 **Precise Alignment**: High-precision polar alignment algorithms
- 📱 **Remote Control**: Web interface and mobile app
- 🖥️ **Local Display**: 2.4" SPI LCD real-time display
- 🌐 **Ecosystem Integration**: INDI protocol support

### Technical Specifications

- **Processor**: Raspberry Pi Zero 2W (ARM Cortex-A53)
- **Camera**: IMX327, SC230AI or SC235HAI sensor (1920x1080)
- **Display**: 2.4" SPI LCD (240x320)
- **Software**: Python 3.12+ + FastAPI

## Quick Start

### Requirements

- Python 3.12+
- Poetry 1.2+
- Raspberry Pi Zero 2W (Raspberry Pi OS)

### Installation

```bash
# Clone the project
git clone https://github.com/OG-star-tech/OGScope.git
cd OGScope

# Install dependencies (using Poetry)
poetry install

# Activate virtual environment
poetry shell

# Run the application
python -m ogscope.main
```

On the Raspberry Pi, one-shot deployment, WiFi hotspot, and **`/debug/system`** are documented in [docs/development/wifi-nm.md](docs/development/wifi-nm.md) and [docs/development/README_EN.md](docs/development/README_EN.md).

### Web Interface Access

After startup, visit: http://raspberrypi.local:8000 or http://<IP>:8000

## Documentation

- **[Documentation index (topics A–E)](docs/README_EN.md)** | [中文](docs/README.md) — board ops, API/contracts, external integration, debug, contributing
- [Quick Start](docs/QUICK_START_EN.md) | [中文](docs/QUICK_START.md)
- [Development Guide](docs/development/README_EN.md) | [中文](docs/development/README.md)

> User manual, assembly guide, and similar extras are not in the repo yet; use the [documentation index](docs/README_EN.md).

## Development

See the [Development Guide](docs/development/README_EN.md) | [中文](docs/development/README.md); all other topics are grouped in the [documentation index](docs/README_EN.md).

### Remote Development Configuration

The current recommended workflow is documented in the
[Development Guide (English)](docs/development/README_EN.md):

1. Write code in local IDE
2. Upload code manually to the dev board
3. Restart and verify service via `systemd`

## Project Structure

```
OGScope/
├── ogscope/           # Main application package
│   ├── core/          # Core contract orchestration
│   ├── domain/        # Domain services
│   ├── web/           # FastAPI web service
│   ├── platform/      # Platform & infrastructure
│   │   ├── hardware/       # Device drivers (camera, WiFi, GPIO, etc.)
│   │   ├── hardware_plane/ # Shared hardware plane (contracts & orchestration)
│   │   ├── adapters/       # Boundary adapters
│   │   ├── ui/             # SPI screen UI (placeholder)
│   │   └── indi/           # INDI integration (placeholder)
│   ├── algorithms/    # Astronomical algorithms
│   └── utils/         # Utility functions
├── tests/            # Test code
├── docs/             # Documentation
├── scripts/          # Deployment scripts
└── web/              # Web frontend resources
```


## License

This project is licensed under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)

- **Attribution (BY)**: Must credit the original author
- **NonCommercial (NC)**: Commercial use is prohibited
- **ShareAlike (SA)**: Derivative works must use the same license

See [LICENSE](LICENSE) file for details.

## Quick Links

- [GitHub Repository](https://github.com/OG-star-tech/OGScope)
- [Issue Tracker](https://github.com/OG-star-tech/OGScope/issues)
- [Discussions](https://github.com/OG-star-tech/OGScope/discussions)

## Contributing

Issues and Pull Requests are welcome! See [Contributing Guide](CONTRIBUTING.md) for details.
