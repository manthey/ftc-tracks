FTC Tracks
----------

Tools for looking at FTC robot logs, hosted at https://manthey.github.io/ftc-tracks

- [Log Viewer](https://manthey.github.io/ftc-tracks/logviewer.html): plot and inspect telemetry logs and videos copied from the robot.
- [get_logs.exe](https://github.com/manthey/ftc-tracks/releases/latest): Windows program that copies logs and videos off a Control Hub (instructions below).
- [CSV Plotter](https://manthey.github.io/ftc-tracks/csvviewer.html): plot columns from any CSV file.
- [PIDF Simulator](https://manthey.github.io/ftc-tracks/pidfdemo.html): simulate PIDF motor control.
- [Track Viewer](https://manthey.github.io/ftc-tracks/tracks.html): plot autonomous paths on a field map.

The robot and tracks are from RoBovines, team 6955.  The python script that parses robot paths expects java code in the style of the [Stampede](https://github.com/robovines6955/Stampede) example auto.

Copying logs off the Control Hub (Windows)
------------------------------------------

`get_logs.exe` copies the telemetry logs, videos and robot configuration from a Control Hub to your computer.  You do not need Python; the program is built automatically from `get_logs.py` by a GitHub Action.

1. Download `get_logs.exe` from the [latest release](https://github.com/manthey/ftc-tracks/releases/latest) (it is in the *Assets* list).  Save it anywhere, for example on the Desktop.  Your browser may warn that the file is not commonly downloaded; choose *Keep*.
2. Make sure Android Studio or the REV Hardware Client is installed.  Either one provides the `adb` tool that talks to the hub.  (Without it, the program falls back to copying through Windows Explorer, which is slower and cannot tell you when the copy is finished.)
3. Turn on the robot and connect the Control Hub to the computer with a USB-C cable.  Wait about ten seconds for Windows to see it.
4. Double-click `get_logs.exe`.  The first time, Windows may show *Windows protected your PC*; click *More info*, then *Run anyway*.  (The program is not signed, which is what that warning is about.)
5. A black window opens and lists each file as it is copied.  When it prints

       ##################################################
       #  SAFE TO UNPLUG: all logs and videos copied  #
       ##################################################

   you can unplug the hub.  The program then converts the videos to MP4, which can take a few minutes, and the window closes by itself when done.  If something went wrong, the window stays open with the error until you press Enter.
6. The files are in a folder on your Desktop named `telemetry-<hub name>`, for example `telemetry-6955-RC`.  Logs are in the folder itself, videos in `videos` (the `.mp4` files are the converted ones), robot configurations in `configs`.  The folder opens automatically when the program finishes.

Running it again only copies files that are new since the last time, so it is fine to run it after every practice.  The viewers above (for example the [log viewer](https://manthey.github.io/ftc-tracks/logviewer.html)) can open the copied files.

If the window says *no Control Hub found*, check the USB cable and that the hub is powered on, then run it again.  If it says *multiple devices attached*, unplug the Driver Station or phone and keep only the Control Hub connected.

### Running get_logs.py directly

The same program can be run as a Python script, which also gives access to its other options (`--process`, `--source`, `--dest`, ...).  With [uv](https://docs.astral.sh/uv/) installed, no other setup is needed:

    uv run get_logs.py --desktop

`--desktop` does what the double-clicked program does.  Run `uv run get_logs.py --help` for the full list of options.  The `--dest` option accepts `{desktop}` and `{hub}` placeholders.
