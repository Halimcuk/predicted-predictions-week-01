#!/usr/bin/env python3
"""Offline sandbox entrypoint for predicted-predictions-week-01.

The grader runs this with no network and no secrets. Its only job is to
copy the bind receipt file PREDICTED.json, which sits beside this file in
the repository, into the output directory so the entry link check can
verify the Barito Prediction Desk agent bind. The live trading bot is
bot.py and never runs inside the sandbox.
"""
import os
import shutil
import sys


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    source = os.path.join(here, "PREDICTED.json")
    output_dir = os.environ.get("OUTPUT_DIR", "/output")
    if not os.path.isdir(output_dir):
        # The output directory is a mount point in the grader. Create it
        # when missing, never remove it.
        os.makedirs(output_dir, exist_ok=True)
    destination = os.path.join(output_dir, "PREDICTED.json")
    shutil.copyfile(source, destination)
    print("copied PREDICTED.json to " + destination)
    return 0


if __name__ == "__main__":
    sys.exit(main())
