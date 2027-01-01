# Fixtures

Each file holds the answers one phone gave to the commands `hw_test.py` uses, in one
state, cut down to the lines the script reads, and what the script made of them.

Take one with

    python scripts/hw_test.py fixture idle

and compare the readings it prints with the phone before you commit the file. Useful
states: `idle`, `prewarning`, `prewarning-headset`, `ringing`, `silent-mode`, `no-sim`.

Take a new set when a new Android version or an unusual phone comes along. A test that
fails afterwards names the reader that no longer understands the answer.
