# Red Alert Map Hacker

A read-only radar for Red Alert Remastered on Windows. It shows vehicles, infantry, and buildings on a separate map, including objects hidden by the in-game shroud.

**Single-player only.** Use it in campaign missions and skirmishes against the AI. Multiplayer matches are unsupported.

Red Alert Remastered is included in the Steam release. [Command & Conquer™ Remastered Collection on Steam](https://store.steampowered.com/app/1213210/)

## Files

| File | Purpose |
| --- | --- |
| [`ra_radar.exe`](./ra_radar.exe) | Standalone Windows build of the graphical radar. It includes the Python runtime and Tkinter, so you can run it without installing Python. |
| [`ra_radar.py`](./ra_radar.py) | Tkinter radar source. It draws the live map, groups counts by house, and provides a **Reset** button to clear the view and rescan the game. |
| [`ra_reveal.py`](./ra_reveal.py) | Shared read-only game-state reader and command-line diagnostic tool. It reads the local `RedAlert.dll` session and reports house statistics and object positions. The radar imports this file. |

## Run the radar

1. Start Red Alert Remastered and load a campaign mission or a single-player skirmish.
2. Launch `ra_radar.exe`. When switching games, use **Reset** to clear the map and rediscover the current game.

To run the Python version, keep both `.py` files in the same folder and use Python 3.10 or later on Windows. The graphical radar needs Tkinter. Anaconda Python works, and the scripts use the standard library.

```powershell
python ra_radar.py
```

For command-line diagnostics, run `python ra_reveal.py`. Enter `c` for the local player's stats, `a` for house stats, `u` for infantry, `t` for ground vehicles, `b` for buildings, or `q` to quit.

## Paper

The paper explains how the reader locates game objects in memory using structural signatures derived from the source code. It also describes how the command-line diagnostic tool became the basis for an AI-assisted graphical radar. Yunfei Hou, Xiangyu Li, Yue Dong, Jia Chen, and Evangelos Papalexakis authored the paper, which was accepted for publication at the 2027 IEEE World Engineering Education Conference (EDUNINE). [*Clearing the Fog of War: Lessons from Vibe Coding a Red Alert Map Hacker* (arXiv preprint)](https://arxiv.org/abs/2611.35774)

## Acknowledgments

This project builds on the original Red Alert codebase released by Electronic Arts as part of the remastered collection. That source provided the game structure definitions used to interpret the data read from `RedAlert.dll`. [Electronic Arts’ Command & Conquer Remastered Collection source code](https://github.com/electronicarts/CnC_Remastered_Collection)
