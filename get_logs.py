#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "tqdm",
#     "opencv-python",
#     "numpy",
#     "pywin32; sys_platform == 'win32'",
#     "pyffmpeg",
# ]
# ///
import argparse
import html
import math
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback

try:
    import pythoncom
    import win32com.client
except ImportError:
    pythoncom = None
    win32com = None
import cv2
import numpy as np
from pyffmpeg import FFmpeg
from tqdm import tqdm

MIN_PLAUSIBLE_MTIME = 631152000  # 1990-01-01 00:00 UTC
# Serial of the attached Control Hub, detected at startup.  When both a
# Control Hub and a Driver Station are plugged in, plain adb commands fail
# with "adb: more than one device/emulator", so every command is targeted
# with -s once the hub is identified.
ADB_SERIAL = None


def adb_cmd(adb, *args):
    """Build an adb command line targeting the detected Control Hub."""
    cmd = [adb]
    if ADB_SERIAL:
        cmd += ['-s', ADB_SERIAL]
    return cmd + list(args)


def note(msg):
    """Print msg on its own line, erasing any progress bar render first."""
    width = shutil.get_terminal_size().columns - 1
    print('\r' + msg[:width].ljust(width))


def find_adb():
    """Return a usable adb executable, or None if adb is unavailable.

    Prefers the copy bundled with the REV Hardware Client, then the Android
    SDK installed by Android Studio (which does not put adb on PATH), then
    whatever is on PATH.  Confirms the executable can start its server before
    trusting it.
    """
    candidates = [
        'C:\\Program Files (x86)\\REV Robotics\\REV Hardware Client\\android-tools\\adb.exe',
        'C:\\Program Files\\REV Robotics\\REV Hardware Client\\android-tools\\adb.exe',
    ]
    for root in [os.environ.get('ANDROID_HOME'),
                 os.environ.get('ANDROID_SDK_ROOT'),
                 os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Android', 'Sdk')]:
        if root:
            candidates.append(os.path.join(root, 'platform-tools', 'adb.exe'))
    candidates.append('adb')
    for adb in candidates:
        try:
            if subprocess.run([adb, 'start-server'], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0:
                return adb
        except OSError:
            continue
    return None


def list_devices(adb):
    """Return the serials of attached devices that are in the ready ('device')
    state.
    """
    result = subprocess.run([adb, 'devices'], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True)
    serials = []
    for line in result.stdout.splitlines()[1:]:
        line = line.rstrip()
        if not line or line.startswith('*'):
            continue
        serial, _, state = line.partition('\t')
        if state.strip() == 'device':
            serials.append(serial.strip())
    return serials


def device_model(adb, serial):
    """Return ro.product.model for a device, or '' if it cannot be read."""
    result = subprocess.run(adb_cmd(adb, '-s', serial, 'shell', 'getprop',
                                    'ro.product.model'),
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True)
    return result.stdout.strip()


def has_telemetry_dir(adb, serial):
    """Return True if /sdcard/FIRST/telemetry exists on the device.

    Used as a fallback identifier: the FTC Robot Controller app (which runs
    only on a Control Hub) writes its logs to that folder.
    """
    result = subprocess.run(
        adb_cmd(adb, '-s', serial, 'shell',
                'test -d /sdcard/FIRST/telemetry && echo yes'),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return 'yes' in result.stdout


def find_control_hub(adb, serials):
    """Return the serial of the Control Hub among serials, or None.

    A Control Hub is identified by its model property ("Control Hub v1.0",
    matching the MTP display name); if no device reports such a model, the
    one carrying the telemetry folder is taken as the hub.
    """
    for serial in serials:
        if 'control hub' in device_model(adb, serial).lower():
            return serial
    for serial in serials:
        if has_telemetry_dir(adb, serial):
            return serial
    return None


def select_control_hub(adb):
    """Detect the Control Hub and target it for all adb commands.

    With a single device attached the serial is left unset so behavior is
    unchanged.  With several attached, the Control Hub is picked explicitly;
    if none can be identified, a clear error is printed instead of adb's
    "more than one device/emulator".
    """
    global ADB_SERIAL
    serials = list_devices(adb)
    if len(serials) <= 1:
        return True
    ADB_SERIAL = find_control_hub(adb, serials)
    if ADB_SERIAL:
        note(f'using Control Hub {ADB_SERIAL}')
        return True
    print('error: multiple devices attached but none could be '
          f'identified as a Control Hub: {", ".join(serials)}')
    return False


def adb_shell_output(adb, *args):
    """Run an adb shell command and return its stripped stdout ('' on any
    failure).
    """
    try:
        result = subprocess.run(adb_cmd(adb, 'shell', *args),
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ''
    return result.stdout.strip()


# Where the FTC Robot Controller app keeps its settings; the robot's network
# name (the one shown on the Driver Station) is the pref_device_name entry.
RC_PREFS = ('/data/data/com.qualcomm.ftcrobotcontroller/shared_prefs/'
            'com.qualcomm.ftcrobotcontroller_preferences.xml')


def hub_name(adb):
    """Return (name, source) for the attached Control Hub, or (None, None).

    The robot controller's network name is preferred.  It is read from the
    app's preferences file, directly (the Control Hub's adb shell runs as
    root) or via run-as; failing that, Android's global device name is used,
    and as a last resort the hub's serial number.
    """
    for prefix in ([], ['run-as', 'com.qualcomm.ftcrobotcontroller']):
        out = adb_shell_output(adb, *prefix, 'cat', RC_PREFS)
        match = re.search(r'name="pref_device_name"[^>]*>([^<]+)<', out)
        if match:
            return html.unescape(match.group(1)).strip(), 'robot controller name'
    out = adb_shell_output(adb, 'settings', 'get', 'global', 'device_name')
    if out and out.lower() != 'null':
        return out, 'android device name'
    out = adb_shell_output(adb, 'getprop', 'ro.serialno')
    if out:
        return out, 'serial number'
    return None, None


def sanitize_name(name):
    """Reduce a device name to characters that are safe in a folder name."""
    return re.sub(r'[^A-Za-z0-9._-]+', '_', name).strip('._') or 'controlhub'


def desktop_dir():
    """Return the user's Desktop folder.

    On Windows the location is read from the registry so a redirected
    Desktop (OneDrive, roaming profiles) is honored; elsewhere ~/Desktop.
    """
    if os.name == 'nt':
        try:
            import winreg
            key_path = (r'Software\Microsoft\Windows\CurrentVersion\Explorer'
                        r'\User Shell Folders')
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                value, _ = winreg.QueryValueEx(key, 'Desktop')
            return os.path.expandvars(value)
        except OSError:
            pass
    return os.path.join(os.path.expanduser('~'), 'Desktop')


def resolve_dest(dest, adb, source):
    """Expand the {desktop} and {hub} placeholders in a destination path.

    {desktop} is the user's Desktop folder.  {hub} is the attached hub's
    name (see hub_name); without adb it falls back to the MTP device name
    that starts the source path.  Returns None if {hub} cannot be resolved.
    """
    if '{hub}' in dest:
        if adb is not None:
            name, origin = hub_name(adb)
            if name is None:
                print('error: could not read a name or serial number from '
                      'the Control Hub')
                return None
        elif source.startswith(('/', '\\')):
            print('error: {hub} in the destination needs an attached hub')
            return None
        else:
            name = source.replace('\\', '/').split('/')[0]
            origin = 'MTP device name'
        print(f'hub name "{name}" (from {origin})')
        dest = dest.replace('{hub}', sanitize_name(name))
    if '{desktop}' in dest:
        dest = dest.replace('{desktop}', desktop_dir())
    return dest


def mtp_scan():
    adb = find_adb()
    if adb is None:
        return
    path = '/sdcard/FIRST/telemetry'
    cmd = adb_cmd(adb, 'shell', 'am', 'broadcast', '-a',
                  'android.intent.action.MEDIA_SCANNER_SCAN_WITH_PATH', '--es',
                  'android.intent.extra.PATH', path)
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print('mtp rescan requested')


def android_path(source):
    r"""Convert a Windows MTP display path to an adb-readable path.

    MTP shows the device as e.g. "Control Hub v1.0\\Internal shared
    storage\\FIRST\\telemetry"; adb needs /sdcard/FIRST/telemetry.  The first
    component is the device's MTP name and is dropped; "Internal shared
    storage" maps to the removable-volume mount point used by Control Hubs.
    """
    parts = source.replace('\\', '/').split('/')
    if parts and parts[0] == '':
        # Already an Android path such as /sdcard/FIRST/telemetry.
        return '/' + '/'.join(p for p in parts if p)
    i = next((n for n, p in enumerate(parts)
              if p.lower() == 'internal shared storage'), None)
    if i is None:
        # No MTP volume name; treat the whole path as being under /sdcard.
        return '/sdcard/' + '/'.join(p for p in parts if p)
    tail = [p for p in parts[i + 1:] if p]
    return '/sdcard/' + '/'.join(tail)


def adb_pull_through_cat(adb, source, staged, progress, stall=5.0):
    """Stream a single file to staged via adb, tolerating read stalls.

    adb pull can block on a specific file for minutes when its on-disk state
    was never cleanly closed (a power cycle or code push skips the close).
    Rather than wait, read the bytes over adb exec-out and abandon the read
    after `stall` seconds with no data.  Whatever landed is the best we will
    ever get and is treated as complete.  Returns the number of bytes written.

    Every byte moved is reported to `progress` (the run-wide bar).

    The read runs in a helper thread and the main loop waits on a queue with a
    timeout, because select() on Windows only supports sockets and would fail
    immediately on a subprocess pipe.
    """
    total = 0
    last = time.monotonic()
    # adb joins its arguments and passes them to the device shell, so the path
    # must be quoted here or names with spaces or shell punctuation break.
    # Discard remote stderr: over a legacy (non shell-protocol) connection it
    # is merged into stdout and would otherwise be stored as file content.
    # start_new_session lets the kill below take out any descendants holding
    # the pipe open; it is ignored on Windows, where the direct kill suffices.
    proc = subprocess.Popen(
        adb_cmd(adb, 'exec-out', f'cat {shlex.quote(source)} 2>/dev/null'),
        stdout=subprocess.PIPE, start_new_session=True)
    chunks = queue.Queue()

    def reader():
        try:
            while True:
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    break
                chunks.put(chunk)
        except OSError:
            pass
        finally:
            chunks.put(None)
            # The reader owns the pipe: closing it here cannot deadlock on the
            # reader's own lock, unlike a close from the main thread.
            proc.stdout.close()

    threading.Thread(target=reader, daemon=True).start()
    try:
        with open(staged, 'wb') as out:
            while True:
                try:
                    chunk = chunks.get(timeout=0.1)
                except queue.Empty:
                    if proc.poll() is not None:
                        break
                    if time.monotonic() - last >= stall:
                        print(f'stalled reading {source}')
                        break
                    continue
                if chunk is None:
                    break
                out.write(chunk)
                total += len(chunk)
                last = time.monotonic()
                progress.update(len(chunk))
    finally:
        if proc.poll() is None:
            try:
                # 9 is SIGKILL; kill the whole session in case a descendant
                # (not adb itself) is the one holding the pipe open.
                os.killpg(os.getpgid(proc.pid), 9)
            except (AttributeError, OSError):
                proc.kill()
            proc.wait()
    return total


def adb_stat(adb, source):
    """Return (size, mtime) of a device file; either may be None if the stat
    failed.
    """
    result = subprocess.run(adb_cmd(adb, 'shell', 'stat', '-c',
                                    shlex.quote('%s %Y'),
                                    shlex.quote(source)),
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True)
    parts = result.stdout.split()
    try:
        return int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return None, None


def adb_pull(adb, source, dest, progress):
    """Pull a single device file into dest, skipping it if already present."""
    os.makedirs(dest, exist_ok=True)
    final = os.path.join(dest, os.path.basename(source.rstrip('/')))
    if os.path.exists(final):
        return True
    parent = os.path.dirname(os.path.abspath(dest)) or os.curdir
    tmp = tempfile.mkdtemp(prefix='.get_logs-', dir=parent)
    try:
        staged = os.path.join(tmp, os.path.basename(source.rstrip('/')))
        # Stat before the pull so the size can be added to the progress
        # bar's total.
        size, mtime = adb_stat(adb, source)
        if size is not None:
            progress.total = (progress.total or 0) + size
        progress.set_description(os.path.basename(source), refresh=False)
        total = adb_pull_through_cat(adb, source, staged, progress)
        # A zero-byte result is either a genuinely empty device file or a
        # failed read; the device-side size tells them apart.  (Legacy
        # exec-out connections do not propagate the remote exit code.)
        if total == 0 and size != 0:
            print(f'adb pull failed for {source}')
            return False
        note(os.path.basename(final))
        os.replace(staged, final)
        if mtime is not None and mtime >= MIN_PLAUSIBLE_MTIME:
            # A Control Hub without a valid clock stamps files at epoch 0
            # plus a little uptime (1969/1970 dates); those carry no
            # information, so the pull time is left in place instead.
            try:
                os.utime(final, (mtime, mtime))
            except OSError:
                pass
        return True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def adb_pull_dir(adb, source, dest, progress):
    """Pull the files of a flat device directory into dest, skipping files
    that already exist locally.

    adb pull of a directory has no incremental mode: it re-transfers every
    file on every run, which over a robot's WiFi link means hundreds of
    megabytes of copying even when nothing is new.  Listing the directory
    first and pulling only the missing files avoids that, and routes each
    file through the stall-tolerant single-file path.  Subdirectories are
    reported and skipped.
    """
    os.makedirs(dest, exist_ok=True)
    result = subprocess.run(adb_cmd(adb, 'shell', 'ls', '-1pA', source),
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True)
    # With -p, ls appends '/' to directories; with -A it also lists dotfiles.
    # Error lines such as "ls: ...: No such file or directory" carry no name.
    names = []
    errored = False
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.endswith('/'):
            print(f'skipping subdirectory {line}')
        elif line.startswith('ls:'):
            errored = True
        else:
            names.append(os.path.basename(line))
    if not names:
        if errored:
            print(f'adb pull failed for {source}')
            return False
        return True  # an empty directory has nothing to pull
    return adb_pull_files(adb, [source.rstrip('/') + '/' + name
                                for name in sorted(names)], dest, progress)


def extract_frames(path, tmp):
    frames = []
    times = []
    chunk = 65536
    with open(path, 'rb') as fptr:
        data = b''
        while True:
            while b'\xff\xd8' not in data:
                oldlen = len(data)
                data += fptr.read(chunk)
                if len(data) == oldlen:
                    break
            s = data.find(b'\xff\xd8')
            if s == -1:
                break
            data = data[s:]
            while b'\xff\xd9' not in data:
                oldlen = len(data)
                data += fptr.read(chunk)
                if len(data) == oldlen:
                    break
            e = data.find(b'\xff\xd9')
            if e == -1:
                break
            e += 2
            frame = data[:e]
            data = data[e:]
            p = frame.find(b'\xff\xfe')
            t = 0
            if p != -1:
                l = int.from_bytes(frame[p + 2:p + 4], 'big')
                try:
                    t = int(frame[p + 4:p + 2 + l].decode('utf8').strip())
                except Exception:
                    t = 0
            dest = os.path.join(tmp, f'{len(frames):08d}.jpg')
            with open(dest, 'wb') as f:
                f.write(frame)
            frames.append(dest)
            times.append(t)
    return frames, times


def encode_frames(frames, times, output_path, ffmpeg_bin, swap_channels):
    """Encode per-frame JPEG files into an MP4, keeping the COM-derived
    per-frame durations.  With swap_channels set, the encoder exchanges R
    and B, which undoes the channel reversal of the raw camera MJPEG.
    process_video passes True as well: its decode/write round trip through
    OpenCV preserves the reversal, so the re-encoded frames need the same
    swap.
    """
    concat = os.path.join(os.path.dirname(frames[0]), 'concat.txt')
    with open(concat, 'w') as out:
        out.write('ffconcat version 1.0\n')
        for idx, path in enumerate(frames):
            path = path.replace('\\', '/')
            out.write(f"file '{path}'\n")
            if idx < len(times) - 1:
                d = (times[idx + 1] - times[idx]) / 1000
            elif len(times) > 1:
                d = (times[-1] - times[-2]) / 1000
            else:
                d = 0.033333
            if d <= 0:
                d = 0.033333
            out.write(f'duration {d:.6f}\n')
        path = frames[-1].replace('\\', '/')
        out.write(f"file '{path}'\n")
        out.write('duration 0.016666\n')
    filters = ['fps=30']
    if swap_channels:
        filters.append('colorchannelmixer=0:0:1:0:0:1:0:0:1:0:0')
    subprocess.run([
        ffmpeg_bin, '-y', '-f', 'concat', '-safe', '0', '-i', concat,
        '-vf', ','.join(filters),
        '-c:v', 'libx264', '-preset', 'medium', '-crf', '23',
        '-pix_fmt', 'yuv420p',
        '-g', '30', '-keyint_min', '30', '-sc_threshold', '0',
        output_path,
    ], check=True)


def mjpeg_to_mp4(input_path, output_path):
    ffmpeg_bin = FFmpeg().get_ffmpeg_bin()
    with tempfile.TemporaryDirectory() as tmp:
        frames, times = extract_frames(input_path, tmp)
        # The raw camera MJPEG stores R and B reversed; the swap in
        # encode_frames restores the colors.
        encode_frames(frames, times, output_path, ffmpeg_bin, True)


# Camera calibrations for --process, as OpenCV pinhole + distortion
# parameters.  'c270' is the FTC SDK 12.0.0 builtin entry for the Logitech
# C270 (USB pid 0x0825, the robot's camera), which is what the RobotCore
# runtime uses; the same values are recorded in the team's
# TeamCode/src/main/res/xml/teamwebcamcalibrations.xml.  The SDK XML stores
# distortionCoefficients as [r0,r1,t0,t1,r2,r3,r4,r5] =
# OpenCV (k1,k2,p1,p2,k3,k4,k5,k6).  --process output is a viewing aid
# only, never for measurement.
CALIBRATIONS = {
    'c270': {
        'size': (640, 480),
        'focal': (822.317, 822.317),
        'principal': (319.495, 242.502),
        'distortion': (-0.0449369, 1.17277, 0.0, 0.0, -3.63244),
    },
}


def moving_average(traj, half):
    """Centered moving average along axis 0.  Near the ends the window
    shrinks to the available samples instead of dragging them to zero.
    """
    csum = np.vstack([np.zeros((1, 2)), np.cumsum(traj, axis=0)])
    out = np.empty_like(traj)
    for i in range(len(traj)):
        lo = max(0, i - half)
        hi = min(len(traj), i + half + 1)
        out[i] = (csum[hi] - csum[lo]) / (hi - lo)
    return out


def estimate_shifts(frames, first, width, height):
    """Per-frame camera translation from whole-frame phase correlation.

    phaseCorrelate returns the content displacement between the frames
    (verified on synthetic images).  An estimate is trusted only when both
    frames carry real content (the camera emits flat frames while
    initializing) and the correlation response is sane, and it is dropped
    when it disagrees with its neighbors: a poisoned estimate would smear
    through the smoothing and blow up the canvas.  A rejected pair freezes
    the trajectory instead of advancing it.
    """
    shifts = np.zeros((len(frames), 2))
    if len(frames) <= 1:
        return shifts
    window = cv2.createHanningWindow((width, height), cv2.CV_32F)
    flat = np.zeros(len(frames), bool)
    resp = np.zeros(len(frames))
    prev = cv2.cvtColor(first, cv2.COLOR_BGR2GRAY).astype(np.float32)
    flat[0] = prev.std() < 2.0
    for idx in range(1, len(frames)):
        cur = cv2.imread(frames[idx], cv2.IMREAD_GRAYSCALE)
        if cur is not None and cur.shape == (height, width):
            cur = cur.astype(np.float32)
            flat[idx] = cur.std() < 2.0
            shifts[idx], resp[idx] = cv2.phaseCorrelate(prev, cur, window)[:2]
            prev = cur
        if idx % 500 == 0:
            note(f'  motion: frame {idx}/{len(frames)}')
    good = np.zeros(len(frames), bool)
    good[1:] = ((resp[1:] >= 0.1) & ~flat[:-1] & ~flat[1:])
    for idx in np.flatnonzero(good):
        lo = max(0, idx - 5)
        hi = min(len(frames), idx + 6)
        if np.abs(shifts[idx] - np.median(shifts[lo:hi], axis=0)).max() > 25.0:
            good[idx] = False
    shifts[~good] = 0.0
    return shifts


def process_video(input_path, output_path, cal_name, smooth_seconds,
                  fixed_size=False):
    """Write output_path: the input video rectified with the camera
    calibration, with frame-to-frame camera shake suppressed.  Viewing aid
    only, never for measurement.

    Each frame is moved by the difference between the cumulated camera
    motion and its low-passed version, which removes high-frequency shake
    while preserving slow (deliberate) movements.  The canvas is grown so
    that every source pixel of every frame stays inside the picture
    (multiple of 16 for H.264); area with no source data is black.

    With fixed_size set, the output is instead cropped back to the original
    frame size, centered on the grown canvas; content pushed out of the
    crop by the shake correction is lost.
    """
    ffmpeg_bin = FFmpeg().get_ffmpeg_bin()
    with tempfile.TemporaryDirectory() as tmp:
        frames, times = extract_frames(input_path, tmp)
        if not frames:
            print(f'no frames in {input_path}; nothing to process')
            return
        first = cv2.imread(frames[0])
        if first is None:
            print(f'error: cannot decode the first frame of {input_path}; '
                  'skipping')
            return
        if len(frames) == 1:
            print(f'only one frame in {input_path}; rectifying without '
                  'stabilization')
        height, width = first.shape[:2]
        cal = CALIBRATIONS[cal_name]
        cal_w, cal_h = cal['size']
        scale_x, scale_y = width / cal_w, height / cal_h
        if abs(scale_x - scale_y) > 0.01:
            print(f'warning: {os.path.basename(input_path)} is '
                  f'{width}x{height}, not the {cal_w}x{cal_h} the '
                  f'{cal_name} calibration was made at; the aspect differs '
                  'so the distortion model is approximate')
        focal = (cal['focal'][0] * scale_x, cal['focal'][1] * scale_y)
        principal = (cal['principal'][0] * scale_x,
                     cal['principal'][1] * scale_y)
        K = np.array([[focal[0], 0, principal[0]],
                      [0, focal[1], principal[1]],
                      [0, 0, 1]])
        dist = np.array(cal['distortion'], np.float64)
        shifts = estimate_shifts(frames, first, width, height)
        # Shake is the part of the camera trajectory that departs from a
        # moving average of it; keep only that part, so slow (deliberate)
        # movements are preserved.
        deltas = np.diff(times)
        deltas = deltas[deltas > 0]
        fps = 1000.0 / np.median(deltas) if len(deltas) else 30.0
        fps = min(max(fps, 5.0), 60.0)
        half = max(1, int(round(smooth_seconds * fps / 2)))
        traj = np.cumsum(shifts, axis=0)
        correction = moving_average(traj, half) - traj

        # Canvas: the rectified extent of every input pixel (the undistorted
        # positions of the input border) grown by the union of the per-frame
        # corrections, so no source pixel ever leaves the picture; rounded
        # up to a multiple of 16 for H.264.
        step = 8
        xs = np.arange(0, width, step)
        ys = np.arange(0, height, step)
        border = np.array([(int(x), int(y)) for x in xs for y in (0, height - 1)] +
                          [(int(x), int(y)) for y in ys for x in (0, width - 1)],
                          np.float32).reshape(-1, 1, 2)
        rect = cv2.undistortPoints(border, K, dist, P=K).reshape(-1, 2)
        left = int(math.floor(rect[:, 0].min() + correction[:, 0].min()))
        top = int(math.floor(rect[:, 1].min() + correction[:, 1].min()))
        right = int(math.ceil(rect[:, 0].max() + correction[:, 0].max()))
        bottom = int(math.ceil(rect[:, 1].max() + correction[:, 1].max()))
        span_w = right - left + 1
        span_h = bottom - top + 1
        canvas_w = span_w + -span_w % 16
        canvas_h = span_h + -span_h % 16
        # Center the content union within the 16-rounded canvas instead of
        # padding only to the right and bottom.
        left -= (canvas_w - span_w) // 2
        top -= (canvas_h - span_h) // 2
        if fixed_size:
            # Crop back to the original frame size, centered on the grown
            # canvas; edges that lose content this way stay lost.
            fixed_w = width + -width % 16
            fixed_h = height + -height % 16
            left += (canvas_w - fixed_w) // 2
            top += (canvas_h - fixed_h) // 2
            canvas_w, canvas_h = fixed_w, fixed_h
        # Pass 2: one remap per frame does the undistortion, the shake
        # correction and the canvas placement in a single resample.  The
        # principal point of the output matrix places the rectified content
        # at its corrected position inside the canvas.
        processed = []
        jpg_params = [int(cv2.IMWRITE_JPEG_QUALITY), 95]
        total = len(frames)
        for idx, path in enumerate(frames):
            img = cv2.imread(path)
            if img is None or img.shape != first.shape:
                if not processed:
                    print(f'error: cannot decode frame {idx} of {input_path};'
                          ' skipping')
                    return
                shutil.copyfile(processed[-1],
                                os.path.join(tmp, f'p{idx:08d}.jpg'))
            else:
                Kc = K.copy()
                Kc[0, 2] = principal[0] + correction[idx, 0] - left
                Kc[1, 2] = principal[1] + correction[idx, 1] - top
                map1, map2 = cv2.initUndistortRectifyMap(
                    K, dist, None, Kc, (canvas_w, canvas_h), cv2.CV_32FC1)
                out = cv2.remap(img, map1, map2, cv2.INTER_LINEAR,
                                borderMode=cv2.BORDER_CONSTANT, borderValue=0)
                dest = os.path.join(tmp, f'p{idx:08d}.jpg')
                cv2.imwrite(dest, out, jpg_params)
                processed.append(dest)
            if idx % 500 == 0:
                note(f'  render: frame {idx}/{total}')
        # The raw MJPEG stores R and B reversed, and the OpenCV decode/write
        # round trip preserves that reversal, so the re-encoded processed
        # frames need the same channel swap as the plain conversion.
        encode_frames(processed, times, output_path, ffmpeg_bin, True)
        amp = np.abs(correction)
        note('')
        size_note = ' (fixed-size crop)' if fixed_size else ''
        print(f'  {total} frames, canvas {canvas_w}x{canvas_h}{size_note}, '
              f'correction p95 {np.percentile(amp, 95):.2f} px, '
              f'max {amp.max():.2f} px')


def mtp_folder(shell, path, label):
    """Navigate the MTP namespace to path, returning the folder or None."""
    folder = shell.Namespace(17)
    for part in path.replace('\\', '/').split('/'):
        found = False
        for item in folder.Items():
            if item.Name == part:
                folder = item.GetFolder
                found = True
                break
        if not found:
            print(f'Failed to find path component "{part}" in "{label}"')
            return None
    return folder


def mtp_copy(shell, source, dest, suffix=None):
    """Copy items in an MTP folder into dest, skipping existing files.

    With suffix set, only items whose name ends with suffix are copied.
    """
    os.makedirs(dest, exist_ok=True)
    folder = shell.Namespace(os.path.abspath(dest))
    for _itemname, item in sorted((item.Name, item) for item in source.Items()):
        if suffix is not None and not item.Name.lower().endswith(suffix):
            continue
        dest_path = os.path.join(dest, item.Name)
        if os.path.exists(dest_path):
            continue
        print(item.Name)
        folder.CopyHere(item, 4 | 16 | 512 | 1024)


def com_read(args):
    """Fallback copy path that uses the Windows COM / MTP shell."""
    if win32com is None:
        print('error: the MTP fallback copy requires Windows; install adb '
              'so it can be used instead')
        return
    mtp_scan()
    pythoncom.CoInitialize()
    try:
        shell = win32com.client.Dispatch('Shell.Application')
        folder = mtp_folder(shell, args.source, args.source)
        if folder is None:
            return
        mtp_copy(shell, folder, args.dest)
        if args.video:
            video_source = args.source.replace('telemetry', 'videos')
            folder = mtp_folder(shell, video_source, video_source)
            if folder is None:
                return
            mtp_copy(shell, folder, os.path.join(args.dest, 'videos'))
    finally:
        pythoncom.CoUninitialize()


def adb_read(adb, args, progress):
    """Preferred copy path that uses adb, avoiding MTP staleness entirely."""
    source = android_path(args.source)
    if not adb_pull_dir(adb, source, args.dest, progress):
        return False
    if args.video:
        video_source = android_path(args.source.replace('telemetry', 'videos'))
        if not adb_pull_dir(adb, video_source,
                            os.path.join(args.dest, 'videos'), progress):
            return False
    return True


def first_root_path(source):
    """Return the device path of the FIRST storage folder that contains the
    given telemetry path.  Robot configuration files live there as <name>.xml
    (see AppUtil.CONFIG_FILES_DIR in the FTC SDK).
    """
    parts = source.rstrip('/').split('/')
    while parts and parts[-1] in ('', '.'):
        parts.pop()
    return '/'.join(parts[:-1])


def adb_pull_files(adb, paths, dest, progress):
    """Pull individual device files into dest, skipping existing files."""
    ok = True
    for source in paths:
        if not adb_pull(adb, source, dest, progress):
            ok = False
    return ok


def adb_pull_configs(adb, args, progress):
    """Pull the robot configuration xml files from the FIRST folder.

    The FTC SDK stores configuration files as <name>.xml directly in
    AppUtil.CONFIG_FILES_DIR; there is no settings subfolder on shared
    storage (app settings live in SharedPreferences).
    """
    root = first_root_path(android_path(args.source))
    dest = os.path.join(args.dest, 'configs')
    os.makedirs(dest, exist_ok=True)
    result = subprocess.run(adb_cmd(adb, 'shell', 'ls', '-1', root + '/*.xml'),
                            capture_output=True,
                            text=True)
    # The device shell expands the glob, so ls reports full device paths.
    # Error lines such as "ls: ...: No such file or directory" are ignored.
    names = sorted({os.path.basename(line.strip())
                    for line in result.stdout.splitlines()
                    if line.strip().endswith('.xml') and
                    not line.strip().startswith('ls:')})
    if not names:
        print(f'no configuration xml files found in {root}')
        return True
    return adb_pull_files(adb, [root + '/' + name for name in names], dest,
                          progress)


def com_read_configs(args):
    """Fallback copy of the configuration xml files via the MTP shell.
    """
    if win32com is None:
        print('error: the MTP fallback copy requires Windows; install adb '
              'so it can be used instead')
        return
    mtp_scan()
    pythoncom.CoInitialize()
    try:
        shell = win32com.client.Dispatch('Shell.Application')
        first = first_root_path(args.source.replace('\\', '/'))
        folder = mtp_folder(shell, first, first)
        if folder is None:
            return
        mtp_copy(shell, folder, os.path.join(args.dest, 'configs'), suffix='.xml')
    finally:
        pythoncom.CoUninitialize()


def run_process(args):
    """Run the --process step over the videos in the destination folder."""
    if args.cal not in CALIBRATIONS:
        print('error: unknown camera ' + repr(args.cal) +
              '; known calibrations: ' + ', '.join(sorted(CALIBRATIONS)))
        return
    video_dir = os.path.join(args.dest, 'videos')
    if not os.path.isdir(video_dir):
        print(f'error: no videos folder in {args.dest}')
        return
    for filename in sorted(os.listdir(video_dir)):
        if filename.endswith(('.mjpeg', '.avi')):
            input_path = os.path.join(video_dir, filename)
            output_path = os.path.join(
                video_dir, os.path.splitext(filename)[0] + '_processed.mp4')
            if not os.path.exists(output_path):
                print(f'Processing {filename}...')
                process_video(input_path, output_path, args.cal,
                              args.smooth, args.fixed_size)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument(
        '--source', '--src',
        default='Control Hub v1.0\\Internal shared storage\\FIRST\\telemetry',
        help='Path on device.  Default is "Control Hub v1.0\\Internal '
        'shared storage\\FIRST\\telemetry"',
    )
    parser.add_argument(
        '--dest',
        help='Local destination path.  Default is "C:\\temp\\telemetry".  '
        '{desktop} expands to the Desktop folder and {hub} to the name of '
        'the attached Control Hub.')
    parser.add_argument(
        '--desktop', action='store_true',
        help='Pull logs, videos and configuration into '
        '{desktop}\\telemetry-{hub} and convert the videos; this is what '
        'the stand-alone get_logs.exe does when double-clicked.  An '
        'explicit --dest overrides the folder.')
    parser.add_argument(
        '--video', '-v', action='store_true',
        help='Also pull videos.')
    parser.add_argument(
        '--config', '-f', action='store_true',
        help='Also back up the robot configuration xml files and the '
        'settings folder from the FIRST storage.')
    parser.add_argument(
        '--convert', '-c', action='store_true',
        help='Convert pulled videos.')
    parser.add_argument(
        '--process', '-p', action='store_true',
        help='Process pulled videos for viewing: rectify with the camera '
        'calibration and suppress frame-to-frame shake.  Writes '
        '<name>_processed.mp4 next to each video.  Playback aid only.')
    parser.add_argument(
        '--cal', default='c270',
        help='Camera calibration for --process.  Default "c270" (the FTC '
        'SDK builtin Logitech C270 entry).')
    parser.add_argument(
        '--smooth', type=float, default=0.75,
        help='Trajectory smoothing window for --process, in seconds.  '
        'Motion slower than this window is kept; only shake is removed.  '
        'Default 0.75.')
    parser.add_argument(
        '--fixed-size', action='store_true',
        help='With --process: crop the output back to the original frame '
        'size, centered on the processed canvas; content pushed out of the '
        'crop is lost.  Default off: the canvas grows to keep every pixel.')
    parser.add_argument(
        '--noread', action='store_true',
        help='Skip reading from the robot.')
    args = parser.parse_args(argv)
    if args.desktop:
        args.video = args.config = args.convert = True
        if args.dest is None:
            args.dest = os.path.join('{desktop}', 'telemetry-{hub}')
    if args.dest is None:
        args.dest = 'C:\\temp\\telemetry'
    if args.convert and not args.video:
        print('error: --convert requires --video')
        return 1
    errors = False
    adb = None
    if not args.noread:
        adb, ok = detect_hub()
        if not ok:
            return 1
    args.dest = resolve_dest(args.dest, adb, args.source)
    if args.dest is None:
        return 1
    if not args.noread:
        if adb is not None:
            errors = not copy_with_adb(adb, args)
        else:
            com_read(args)
            if args.config:
                com_read_configs(args)
    if args.convert:
        run_convert(args)
    if args.process:
        run_process(args)
    print(f'Done.  Files are in {args.dest}')
    if args.desktop and not errors and hasattr(os, 'startfile'):
        # Show the result: open the destination folder in Explorer.
        os.startfile(args.dest)
    return 1 if errors else 0


def detect_hub():
    """Locate adb and the attached Control Hub.

    Returns (adb, ok).  adb is None when no adb is available (the MTP
    fallback is used instead); ok is False when adb is available but no
    usable hub was found, after printing why.
    """
    adb = find_adb()
    if adb is None:
        return None, True
    if not list_devices(adb):
        print('error: no Control Hub found.  Connect it with a USB cable, '
              'make sure it is powered on, and run again.')
        return adb, False
    return adb, select_control_hub(adb)


def copy_with_adb(adb, args):
    """Copy everything requested from the hub over adb and report whether
    the hub can be unplugged.  Returns True if every copy succeeded.
    """
    progress = tqdm(total=None, unit='B', unit_scale=True,
                    unit_divisor=1024, delay=5.0)
    try:
        ok = adb_read(adb, args, progress)
        if not ok:
            print('error: adb copy failed')
        if args.config and not adb_pull_configs(adb, args, progress):
            print('error: configuration copy failed')
            ok = False
    finally:
        progress.close()
    note('')
    if ok:
        banner = '#  SAFE TO UNPLUG: all logs and videos copied  #'
        print('#' * len(banner))
        print(banner)
        print('#' * len(banner))
    else:
        print('NOT SAFE TO UNPLUG: some files were not copied; '
              'see the errors above and run again.')
    return ok


def run_convert(args):
    """Convert each pulled video that has no MP4 yet."""
    video_dir = os.path.join(args.dest, 'videos')
    if not os.path.isdir(video_dir):
        return
    for filename in sorted(os.listdir(video_dir)):
        if filename.endswith(('.mjpeg', '.avi')):
            input_path = os.path.join(video_dir, filename)
            output_path = os.path.join(video_dir, os.path.splitext(filename)[0] + '.mp4')
            if not os.path.exists(output_path):
                print(f'Converting {filename} to MP4...')
                mjpeg_to_mp4(input_path, output_path)


def run():
    """Entry point.

    The stand-alone executable, when started without arguments (that is,
    double-clicked), behaves as --desktop and, if anything failed, waits for
    a key press so the error stays readable before the window closes.
    """
    argv = sys.argv[1:]
    frozen = getattr(sys, 'frozen', False)
    if frozen and not argv:
        argv = ['--desktop']
    try:
        code = main(argv)
    except Exception:
        traceback.print_exc()
        code = 1
    if code and frozen and not sys.argv[1:]:
        print('\nSomething went wrong (see above).  Press Enter to close this window.')
        try:
            input()
        except EOFError:
            pass
    sys.exit(code)


if __name__ == '__main__':
    run()
