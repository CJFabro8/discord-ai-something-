"""Startup file for hosting panels.

Most Python hosting panels ask for a "startup file" or "main file". Point it at
this file (main.py). It simply launches the Seris bot package.
"""

from bot.main import main

if __name__ == "__main__":
    main()
