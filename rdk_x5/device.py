#!/usr/bin/env python3
"""Local/SSH management entry; does not require Qt for stop/status/logs."""
from mt_laser_device.remote import main

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as exc:
        raise SystemExit(str(exc))
