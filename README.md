# Red Alert Map Hacker

> **Single-player only.** The radar works in Red Alert campaign missions and local skirmishes against the AI. Multiplayer matches are unsupported.

This Windows tool opens a separate radar window that shows vehicles, infantry, and buildings, even under the in-game shroud. It reads the running game’s memory and leaves the game itself untouched.

You’ll need **Red Alert Remastered**, which comes with [Command & Conquer™ Remastered Collection on Steam](https://store.steampowered.com/app/1213210/).

## Get started

1. [Download `ra_radar.exe`](./ra_radar.exe?raw=true). This is the standalone Windows app.
2. Open Red Alert Remastered and start a campaign mission or an AI skirmish.
3. Run `ra_radar.exe`. When you switch games, click **Reset** to clear the old map and scan the current session.

## What’s in this repository?

- **[`ra_radar.exe`](./ra_radar.exe)** is the ready-to-run radar. Python and Tkinter are bundled.
- **[`ra_radar.py`](./ra_radar.py)** is the radar’s Python interface. It draws the live map, shows counts for each house, and handles **Reset**.
- **[`ra_reveal.py`](./ra_reveal.py)** reads the local `RedAlert.dll` session. You can run it on its own to inspect player stats and object positions from the command line. The graphical radar uses the same reader.

### Run from source

Keep both Python files in the same folder. Use Python 3.10 or later on Windows with Tkinter installed. Anaconda Python works. Both scripts use the standard library.

```powershell
python ra_radar.py
```

For the command-line view, run `python ra_reveal.py`. Press `c` for your stats, `a` for house stats, `u` for infantry, `t` for ground vehicles, `b` for buildings, or `q` to quit.

## How it works

The paper walks through how the reader uses patterns from the game’s source code to find objects in memory, and how the command-line tool became the basis for the radar. Yunfei Hou, Xiangyu Li, Yue Dong, Jia Chen, and Evangelos Papalexakis wrote the paper, which was accepted for publication at **2027 IEEE World Engineering Education Conference (EDUNINE 2027)**.

[Read the arXiv preprint, *Clearing the Fog of War: Lessons from Vibe Coding a Red Alert Map Hacker*](https://arxiv.org/abs/2611.35774)

## Acknowledgments

The project builds on the original Red Alert codebase released by Electronic Arts. The game’s structure definitions helped us interpret the data in `RedAlert.dll`.

[Electronic Arts’ Command & Conquer Remastered Collection source code](https://github.com/electronicarts/CnC_Remastered_Collection)
