#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "pyffmpeg",
#   "Pillow>=10.1",
# ]
# ///
"""Build a combined match video from robot logs and camera videos.

The title file names the event and lists its matches, in play order:

    event John Jay Qualifier
    match 7
    1035 1036
    playoff 4
    1082 1083

"event" (optional) begins every card title; "match N" / "playoff N"
start a block; the numbers after a header (same line or following
lines until the next header) are that match's recorded runs, in play
order.  Blank lines and # comment lines are ignored.

Each run is trimmed to the part AFTER the START event, which is the
first "loop time" row of its log.  All runs are concatenated into a
single output video named after the title file (or --output), each run
preceded by its title card.  The Auto/Tele label of a card comes from
the run's own log (an OpMode name containing "Auto", such as
log_1082_Auto.csv, is Auto; anything else, such as
log_1083_BioBuzz.csv, is Tele) and runs are ordered Auto first within
each match, so the file itself never states Auto or Tele.

Timing: by definition, the last video frame corresponds to the last log
entry.  Camera and log timestamps come from the same system clock, so
they run at the same rate; only their zero points differ (video zero is
the start of recording, log zero is the OpMode init).  The START event
is the first "loop time" row of the log, known to within one loop
(~40 ms).  With equal rates and the end anchor, the START event sits
exactly (log_end - loop_start) seconds before the last video frame, so
we keep the last that-many seconds of the video.  The zero of the video
is never referenced, so the clock offset between camera and log does
not matter.

The raw .mjpeg files are used directly: they carry the camera's exact
per-frame COM timestamps, so no container duration guesswork is
needed.  The camera's R/B channel reversal is undone with the same
channel swap as get_logs.py.

Each video part is rotated 90 degrees counterclockwise (the right side
becomes the top).

Each video part is preceded by a black title card of the output frame
size.  The title is split on " - " into centered lines, wrapped if
needed.
"""

import argparse
import csv
import glob
import os
import re
import subprocess
import sys
import tempfile

from PIL import Image, ImageDraw, ImageFont

SWAP = 'colorchannelmixer=0:0:1:0:0:1:0:0:1:0:0'  # exchange R and B
FONT_CANDIDATES = [
    '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
    '/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf',
    '/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf',
    'C:/Windows/Fonts/arialbd.ttf',
    'C:/Windows/Fonts/segoeuib.ttf',
    'C:/Windows/Fonts/calibrib.ttf',
    '/System/Library/Fonts/Supplemental/Arial Bold.ttf',
    '/Library/Fonts/Arial Bold.ttf',
]


def eprint(*args):
    print(*args, file=sys.stderr)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description='Combine the post-START parts of match videos, each '
                    'preceded by a black title card.')
    parser.add_argument('titles', help='title file: title line, then one '
                        'line of video numbers, repeating')
    parser.add_argument('--logs', required=True,
                        help='folder with the log_NNNN_*.csv files')
    parser.add_argument('--videos', required=True,
                        help='folder with the video_NNNN_* files')
    parser.add_argument('--output', metavar='FILE',
                        help='output video file (default: <titles file '
                        'name>.mp4 in the current folder)')
    parser.add_argument('--title-duration', type=float, default=0.25,
                        help='seconds each title card is shown '
                        '(default: 0.25)')
    parser.add_argument('--fps', type=float, default=30,
                        help='output frame rate (default: 30)')
    parser.add_argument('--crf', type=int, default=20,
                        help='x264 quality, lower is better (default: 20)')
    parser.add_argument('--font', help='path to a bold .ttf font; '
                        'a platform default is used otherwise')
    parser.add_argument('--fontsize', type=int,
                        help='force the title font size in pixels')
    parser.add_argument('--ffmpeg', help='ffmpeg executable; by default the '
                        'one bundled with pyffmpeg is used')
    parser.add_argument('--only', action='append', metavar='TEXT',
                        help='only process titles containing this substring; '
                        'may be repeated')
    parser.add_argument('--dry-run', action='store_true',
                        help='print the cut plan without encoding')
    parser.add_argument('--keep', action='store_true',
                        help='keep intermediate files in OUT/_work')
    return parser.parse_args(argv)


def header(path, lineno, head, tokens):
    """Parse a match/playoff header line; return (kind, match, numbers)."""
    rest = tokens[1:]
    if head == 'playoff' and rest and rest[0].lower() == 'match':
        rest = rest[1:]
    if not rest or not rest[0].isdigit():
        eprint(f'error: {path}:{lineno}: "{head}" needs a match number')
        sys.exit(1)
    bad = [t for t in rest[1:] if not t.isdigit()]
    if bad:
        eprint(f'error: {path}:{lineno}: not video numbers: '
               f'{" ".join(bad)}')
        sys.exit(1)
    kind = 'Match' if head == 'match' else 'Playoff Match'
    return kind, rest[0], list(rest[1:])


def parse_titles(path):
    """Parse the block-format title file.

    event NAME       optional; must come first; starts every card title
    match N          starts a match block
    playoff [match] N   starts a playoff block
    N N N            video numbers for the current block, on the header
                     line or on following lines until the next header
    Blank lines and lines starting with '#' are ignored.  Returns a
    list of (card_base, [numbers]) in file order.
    """
    entries = []
    event = ''
    base = None
    numbers = []

    def close_block():
        nonlocal base, numbers
        if base is not None:
            if not numbers:
                eprint(f'error: {path}: no video numbers for {base!r}')
                sys.exit(1)
            entries.append((base, numbers))
            base = None
            numbers = []

    with open(path) as fptr:
        for lineno, raw in enumerate(fptr, 1):
            line = raw.strip()
            if not line or line.startswith('#'):
                continue
            tokens = line.split()
            head = tokens[0].lower()
            if head == 'event':
                if base is not None or entries:
                    eprint(f'error: {path}:{lineno}: "event" must come '
                           'before any match or playoff line')
                    sys.exit(1)
                if len(tokens) < 2:
                    eprint(f'error: {path}:{lineno}: "event" needs a name')
                    sys.exit(1)
                event = line.split(None, 1)[1].strip()
                continue
            if head in ('match', 'playoff'):
                close_block()
                kind, match_num, nums = header(path, lineno, head, tokens)
                base = f'{event} - {kind} {match_num}' if event \
                    else f'{kind} {match_num}'
                numbers = nums
                continue
            if not all(t.isdigit() for t in tokens):
                eprint(f'error: {path}:{lineno}: expected video numbers, '
                       f'got {line!r}')
                sys.exit(1)
            if base is None:
                eprint(f'error: {path}:{lineno}: numbers before any '
                       'match or playoff line')
                sys.exit(1)
            numbers.extend(tokens)
    close_block()
    return entries


def find_ffmpeg(args):
    if args.ffmpeg:
        return args.ffmpeg
    import logging

    from pyffmpeg import FFmpeg
    disabled = logging.root.manager.disable
    logging.disable(logging.INFO)  # pyffmpeg logs every step at INFO
    try:
        return FFmpeg().get_ffmpeg_bin()
    finally:
        logging.disable(disabled)


def jpeg_dims(frame):
    """Return (width, height) from the first SOF marker of a JPEG."""
    i = 2  # skip SOI
    n = len(frame)
    while i + 4 <= n:
        if frame[i] != 0xFF:
            i += 1
            continue
        m = frame[i + 1]
        if m == 0xFF:  # fill byte
            i += 1
            continue
        if m == 0xD8 or m == 0x01 or 0xD0 <= m <= 0xD7:
            i += 2  # standalone markers
            continue
        if m == 0xDA:  # start of scan: no SOF before it
            break
        seglen = int.from_bytes(frame[i + 2:i + 4], 'big')
        if seglen < 2:
            break
        if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
            height = int.from_bytes(frame[i + 5:i + 7], 'big')
            width = int.from_bytes(frame[i + 7:i + 9], 'big')
            return width, height
        i += 2 + seglen
    return None


def scan_mjpeg(path):
    """Walk a raw camera mjpeg once.

    The COM comment of each frame carries its capture time in ms; the
    first frame's SOF marker gives the dimensions.  Returns a dict with
    count, span (first to last COM, seconds), rate (average fps for the
    ffmpeg input), duration (span plus one average frame), and w, h.
    """
    times = []
    dims = None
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
            times.append(t)
            if dims is None:
                dims = jpeg_dims(frame)
    if len(times) < 2 or times[-1] <= times[0]:
        eprint(f'error: no usable COM timestamps in {path}')
        sys.exit(1)
    if not dims or not dims[0] or not dims[1]:
        eprint(f'error: no SOF dimensions in {path}')
        sys.exit(1)
    span = (times[-1] - times[0]) / 1000.0
    rate = (len(times) - 1) / span
    return {
        'count': len(times), 'span': span, 'rate': rate,
        'duration': span + 1.0 / rate, 'w': dims[0], 'h': dims[1],
    }


def log_times(log_path):
    """Return (first_loop_time, last_row_time) in log seconds."""
    with open(log_path, newline='') as fptr:
        rows = list(csv.DictReader(fptr))
    loop_start = None
    last = None
    for row in rows:
        try:
            elapsed = float(row.get('elapsed'))
        except (TypeError, ValueError):
            continue
        last = elapsed
        if loop_start is None and \
                (row.get('caption') or '').strip() == 'loop time':
            loop_start = elapsed
    if loop_start is None:
        msg = f'no "loop time" row in {log_path}'
        raise ValueError(msg)
    return loop_start, last


def resolve_id(number, args):
    """Return (log_path, video_path) for one title-file number."""
    padded = f'{int(number):04d}'
    logs = sorted(glob.glob(os.path.join(args.logs, f'log_{padded}_*.csv')))
    if not logs:
        return None, None
    if len(logs) > 1:
        eprint(f'  warning: {number}: multiple logs match, using '
               f'{os.path.basename(logs[0])}')
    video = os.path.join(args.videos, f'video_{padded}_rawUp.mjpeg')
    if not os.path.exists(video):
        return logs[0], None
    return logs[0], video


def find_font(args):
    if args.font:
        if not os.path.exists(args.font):
            eprint(f'error: font not found: {args.font}')
            sys.exit(1)
        return args.font
    for cand in FONT_CANDIDATES:
        if os.path.exists(cand):
            return cand
    return None  # fall back to Pillow's default font


def wrap(text, font, max_w, measurer):
    words = text.split()
    lines = []
    cur = ''
    for word in words:
        trial = f'{cur} {word}' if cur else word
        if not cur or measurer(trial, font) <= max_w:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def render_card(title, out_png, width, height, font_path, forced_size):
    """Render the title card: black background, centered title lines.

    The title is split on " - " and each part is wrapped as needed.  The
    font size shrinks until the block fits; forced_size pins it.
    """
    scratch = Image.new('RGB', (width, height))
    draw = ImageDraw.Draw(scratch)

    def measure(text, font):
        return draw.textlength(text, font=font)

    def layout(size):
        font = ImageFont.truetype(font_path, size)
        lines = []
        for part in [p.strip() for p in title.split(' - ')]:
            lines.extend(wrap(part, font, int(width * 0.92), measure))
        line_h = size + max(4, size // 3)
        return font, lines, line_h

    if forced_size:
        size = forced_size
        font, lines, line_h = layout(size)
    else:
        size = max(12, int(height * 0.12))
        while size > 10:
            font, lines, line_h = layout(size)
            if len(lines) * line_h <= height * 0.5:
                break
            size -= 2
        font, lines, line_h = layout(size)
    gap = max(2, line_h // 10)
    total = len(lines) * line_h + (len(lines) - 1) * gap
    y = (height - total) // 2
    image = Image.new('RGB', (width, height), (0, 0, 0))
    draw = ImageDraw.Draw(image)
    for line in lines:
        w = draw.textlength(line, font=font)
        draw.text(((width - w) / 2, y), line, font=font, fill=(255, 255, 255))
        y += line_h + gap
    image.save(out_png)


def build_entry(ffmpeg_bin, parts, args, font_path, work_dir,
                out_path):
    """Encode title cards + trimmed segments in one pass (concat filter)."""
    fps = args.fps
    fps_i = max(1, int(round(fps)))
    td = args.title_duration
    cmd = [ffmpeg_bin, '-y', '-hide_banner', '-loglevel', 'error']
    chains = []
    labels = []
    total = 0.0
    for idx, part in enumerate(parts):
        card_png = os.path.join(work_dir, f'card_{idx:02d}.png')
        render_card(part['card_title'], card_png, part['out_w'],
                    part['out_h'], font_path, args.fontsize)
        cmd += ['-loop', '1', '-i', card_png]
        cmd += ['-framerate', f"{part['rate']:.6f}"]
        cmd += ['-i', part['video']]
        # black title card for a fixed time
        chains.append(
            f'[{2 * idx}:v]fps={fps},setsar=1,'
            f'trim=duration={td:.4f},setpts=PTS-STARTPTS[c{idx}]')
        # the part after START, R/B swapped, rotated 90 deg CCW
        chains.append(
            f'[{2 * idx + 1}:v]{SWAP},transpose=cclock,setsar=1,'
            f'fps={fps},trim=start={part["start"]:.4f},'
            f'setpts=PTS-STARTPTS[v{idx}]')
        labels += [f'[c{idx}]', f'[v{idx}]']
        total += td + part['dur']
    graph = ';'.join(chains) + ';' + ''.join(labels) + \
        f'concat=n={len(labels)}:v=1:a=0'
    cmd += [
        '-filter_complex', graph,
        # the looped card inputs are infinite; this stops the encode
        '-t', f'{total + 1.0:.3f}',
        '-c:v', 'libx264', '-preset', 'medium', '-crf', str(args.crf),
        '-pix_fmt', 'yuv420p',
        '-g', str(fps_i), '-keyint_min', str(fps_i), '-sc_threshold', '0',
        '-movflags', '+faststart',
        out_path,
    ]
    subprocess.run(cmd, check=True)
    return out_path


def log_kind(log_path):
    """Classify a log as Auto or Tele from its OpMode name."""
    match = re.match(r'log_\d+_(.*)\.csv', os.path.basename(log_path))
    stem = match.group(1) if match else ''
    return 'Auto' if 'auto' in stem.lower() else 'Tele'


def collect_parts(numbers, args):
    """Resolve, time, and plan one match's runs.  Returns (parts, failed)."""
    parts = []
    failed = False
    for number in numbers:
        log_path, video = resolve_id(number, args)
        if video is None:
            eprint(f'  error: {number}: no matching log or '
                   f'video_{int(number):04d}_rawUp.mjpeg')
            failed = True
            continue
        try:
            loop_start, log_end = log_times(log_path)
        except ValueError as exc:
            eprint(f'  error: {exc}')
            failed = True
            continue
        keep = log_end - loop_start
        info = scan_mjpeg(video)
        # the last frame's COM timestamp is the end anchor, per the
        # correlation definition; the video zero is never used
        start = max(0.0, info['span'] - keep)
        parts.append({
            'number': number, 'video': video, 'log': log_path,
            'kind': log_kind(log_path),
            'loop_start': loop_start, 'log_end': log_end,
            'keep': keep, 'start': start, 'rate': info['rate'],
            'duration': info['duration'],
            'dur': info['duration'] - start,
            'out_w': info['h'], 'out_h': info['w'],  # by rotation
        })
    return parts, failed


def order_and_report(base, parts):
    """Order a match's runs Auto first, label cards, print the plan."""
    parts.sort(key=lambda p: p['kind'] != 'Auto')  # Auto first
    for part in parts:
        part['card_title'] = f"{base} - {part['kind']}"
    counts = {}
    for part in parts:
        counts[part['kind']] = counts.get(part['kind'], 0) + 1
    for kind, count in counts.items():
        if count > 1:
            eprint(f'  warning: {base}: {count} {kind} runs')
    for part in parts:
        note = '' if part['start'] > 0 else ' (whole video)'
        print(f"  {part['number']}: "
              f"{os.path.basename(part['log'])} [{part['kind']}] "
              f"START@{part['loop_start']:.3f}s "
              f"end@{part['log_end']:.3f}s "
              f"keep {part['keep']:.2f}s of {part['duration']:.2f}s "
              f"-> cut from {part['start']:.2f}s{note}")


def main(argv=None):
    args = parse_args(argv)
    entries = parse_titles(args.titles)
    if args.only:
        entries = [(t, ns) for t, ns in entries
                   if any(text in t for text in args.only)]
    if not entries:
        eprint('error: no title entries')
        sys.exit(1)
    font_path = find_font(args)
    if font_path is None and not args.dry_run:
        eprint('warning: no bold font found; using Pillow default')
    stem = os.path.splitext(os.path.basename(args.titles))[0]
    out_path = args.output or stem + '.mp4'
    out_dir = os.path.dirname(out_path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    work_root = os.path.join(out_dir or '.', '_work')
    if args.keep:
        os.makedirs(work_root, exist_ok=True)
    ffmpeg_bin = find_ffmpeg(args)
    failed = False
    all_parts = []
    total = 0.0

    for base, numbers in entries:
        print(base)
        parts, bad = collect_parts(numbers, args)
        failed = failed or bad
        if not parts:
            continue
        order_and_report(base, parts)
        all_parts.extend(parts)
        total += sum(args.title_duration + part['dur'] for part in parts)
        return 1
    secs = int(round(total))
    length = (f'{secs // 3600}:{secs % 3600 // 60:02d}:{secs % 60:02d}'
              if secs >= 3600 else f'{secs // 60}:{secs % 60:02d}')
    if args.dry_run:
        print(f'-> {out_path} (dry run, ~{length})')
        return 1 if failed else 0
    if args.keep:
        os.makedirs(work_root, exist_ok=True)
        build_entry(ffmpeg_bin, all_parts, args, font_path, work_root,
                    out_path)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            build_entry(ffmpeg_bin, all_parts, args, font_path, tmp,
                        out_path)
    print(f'-> {out_path}')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
