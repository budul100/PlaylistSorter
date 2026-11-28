#!/usr/bin/env python3
"""
Harmonic Playlist Optimizer

Reorders an M3U playlist by Camelot Wheel compatibility and tempo, using Simulated Annealing.
BPM and Camelot key are read from the audio file tags (see read_track_metadata). If a file has
no usable tags, an existing metadata comment line of the playlist ('# 3 | 8A | 128 BPM') is
used as fallback. Tracks that cannot be optimized (missing tags, unreadable files) are written
to a second playlist, appended to the sorted one, or omitted (see --unsorted).

Usage:
    python playlist-sorter.py <input.m3u> [output.m3u] [options]
"""
import argparse
import codecs
import math
import os
import random
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed

try:
    import mutagen
    from mutagen.mp4 import MP4Tags
except ImportError:
    print("Error: The 'mutagen' library is missing. Install it with: pip install mutagen")
    sys.exit(1)

# --- Configuration ---------------------------------------------------------
# The optimizer MINIMIZES the total cost of the playlist. One transition costs
#   KEY_WEIGHT * key cost + TEMPO_WEIGHT * tempo cost (+ trend penalty).

# Tempo. Gaps are RELATIVE (percent) and symmetric. Half/double time counts as a match
# (70 vs 140 BPM is a gap of 0 %), with a small penalty because it is the less safe match.
# The "OK" limit matches the sync window of midiAutoDJ. The cost grows in three linear
# sections (good, ok, beyond), so larger gaps are always worse, not just "bad".
BPM_GOOD_PERCENT = 4.0          # Up to this gap: cheap
BPM_OK_PERCENT = 8.0            # Up to this gap: still inside the sync window
BPM_MAX_PERCENT = 30.0          # Above this gap: transition is practically forbidden (hard limit)
TEMPO_COST_GOOD = 0.25          # Cost per percent of gap (up to BPM_GOOD_PERCENT)
TEMPO_COST_OK = 0.5             # Cost per percent of gap (BPM_GOOD_PERCENT to BPM_OK_PERCENT)
TEMPO_COST_BEYOND = 1.0         # Cost per percent of gap (above BPM_OK_PERCENT)
TEMPO_COST_LIMIT = 100.0        # Added above BPM_MAX_PERCENT
HALF_DOUBLE_PENALTY = 0.0       # Added when a half/double time relation is used (midiAutoDJ handles it well, so 0)
VARIATION_BONUS = 0.1           # Prefer a small tempo change over exactly identical BPM (inside OK window)

# Key (Camelot Wheel), cost of the step from track A to track B:
#   same key 0 | +/-1 hour or relative major/minor (A <-> B) 1 | +2 hours (energy boost) 2
#   +7 hours (semitone up) 3 | everything else is a clash with cost 4 to 9
KEY_CLASH_COST = 4.0            # From this key cost on, a transition is reported as WEAK

KEY_WEIGHT = 1.0
TEMPO_WEIGHT = 1.0
ALLOW_HALF_DOUBLE = True

# Optional tempo trend: "none", "up" (slow to fast) or "down" (fast to slow).
# Adds TREND_PENALTY to transitions in the wrong direction (only within the OK tempo window).
TEMPO_TREND = "none"
TREND_PENALTY = 0.3

# Optional tempo waves over the whole playlist (--waves N): N fast peaks, e.g. N=2 gives
# slow - fast - slow - fast - slow. The optimizer may start with a slow or a fast section
# (--wave-start auto). Each track is compared by its tempo RANK (slowest = 0, fastest = 1)
# with a triangle-shaped target curve, so the wave works for any BPM range.
WAVE_WEIGHT = 3.0               # Cost of a track that is off the curve by its full rank range
WAVE_FOLD_LOW = None            # Start of the tempo octave for the wave (None = automatic, see --fold-low)

# --- Simulated Annealing Settings ---
SA_ITERATIONS_PER_TRACK = 3000  # Optimization steps per track and restart
SA_MIN_ITERATIONS = 150000      # Lower bound of steps per restart (small playlists)
SA_RESTARTS = 8                 # Independent runs (in parallel), the best result is kept
SA_START_TEMP = 6.0             # Start temperature (about the size of one key clash)
SA_END_TEMP = 0.02              # End temperature (practically greedy)
# ---------------------------------------------------------------------------

UNSORTED_MODES = ("separate", "append", "omit")
META_COMMENT_RE = re.compile(r"^#\s*\d+\s*\|\s*(\d{1,2}[AaBb])\s*\|\s*(\d+(?:[.,]\d+)?)\s*BPM")


# --- Tag handling ----------------------------------------------------------

def parse_camelot(text):
    """Converts a Camelot key text (e.g. '8A', '08a', '8A - Energy 6') into (number, letter)."""
    if not text:
        return None
    words = str(text).strip().split()
    if not words:
        return None
    match = re.fullmatch(r"(\d{1,2})([AaBb])", words[0])
    if not match:
        return None
    number = int(match.group(1))
    if number < 1 or number > 12:
        return None
    return (number, match.group(2).upper())


def parse_bpm(text):
    """Converts a BPM tag value into a float. Returns None if it is not plausible."""
    try:
        bpm = float(str(text).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None
    if bpm < 20.0 or bpm > 400.0:
        return None
    return bpm


def frame_text(frame):
    """First text value of an ID3 frame, or None."""
    text = getattr(frame, "text", None)
    if text:
        return str(text[0])
    return None


def id3_candidates(tags):
    """Returns (bpm candidates, key candidates) of an ID3 tag, in priority order."""
    bpm_values = []
    key_values = []
    for frame in tags.getall("TBPM"):
        bpm_values.append(frame_text(frame))
    for frame in tags.getall("TXXX"):
        description = str(getattr(frame, "desc", "")).upper()
        if description == "BPM":
            bpm_values.append(frame_text(frame))
        elif description in ("KEY", "INITIALKEY"):
            key_values.append(frame_text(frame))
    # Camelot keys are usually written to the comment (Mixed In Key), so comments come first.
    comment_values = [frame_text(frame) for frame in tags.getall("COMM")]
    key_values = comment_values + [frame_text(frame) for frame in tags.getall("TKEY")] + key_values
    return bpm_values, key_values


def vorbis_candidates(tags):
    """Returns (bpm candidates, key candidates) of a Vorbis comment style tag (FLAC, OGG, Opus)."""
    bpm_values = list(tags.get("bpm") or [])
    key_values = []
    for name in ("comment", "description", "initialkey", "key"):
        key_values.extend(tags.get(name) or [])
    return bpm_values, key_values


def mp4_candidates(tags):
    """Returns (bpm candidates, key candidates) of an MP4/M4A tag."""
    bpm_values = [str(value) for value in (tags.get("tmpo") or [])]
    key_values = [str(value) for value in (tags.get("\xa9cmt") or [])]
    for name in tags.keys():
        if name.lower().startswith("----:com.apple.itunes:") and name.lower().endswith(("initialkey", ":key")):
            for value in tags[name]:
                key_values.append(bytes(value).decode("utf-8", errors="ignore"))
    return bpm_values, key_values


def read_track_metadata(abs_path):
    """Reads BPM and Camelot key. Returns (bpm, key_tuple, problem). problem is None on success."""
    if not os.path.isfile(abs_path):
        return None, None, "file not found"
    try:
        audio = mutagen.File(abs_path)
    except Exception as exc:  # Corrupt files raise many different exception types
        return None, None, "unreadable (%s)" % exc.__class__.__name__
    if audio is None:
        return None, None, "unsupported file format"
    tags = audio.tags
    if not tags:
        return None, None, "no tags"

    if hasattr(tags, "getall"):
        bpm_values, key_values = id3_candidates(tags)
    elif isinstance(tags, MP4Tags):
        bpm_values, key_values = mp4_candidates(tags)
    else:
        bpm_values, key_values = vorbis_candidates(tags)

    bpm = None
    for value in bpm_values:
        bpm = parse_bpm(value)
        if bpm is not None:
            break
    key_tuple = None
    for value in key_values:
        key_tuple = parse_camelot(value)
        if key_tuple is not None:
            break

    if bpm is None and key_tuple is None:
        return None, None, "no BPM and no Camelot key"
    if bpm is None:
        return None, key_tuple, "no usable BPM tag"
    if key_tuple is None:
        return bpm, None, "no Camelot key (first word of comment/TKEY)"
    return bpm, key_tuple, None


# --- Scoring ---------------------------------------------------------------

def key_cost(key_a, key_b):
    """Cost of the key step from key_a to key_b on the Camelot Wheel (0 = perfect)."""
    num_a, letter_a = key_a
    num_b, letter_b = key_b
    diff = (num_b - num_a) % 12
    distance = min(diff, 12 - diff)
    if letter_a == letter_b:
        if diff == 7:  # +7 hours on the wheel is one semitone up
            return 3.0
        return (0.0, 1.0, 2.0, 4.0, 5.0, 6.0, 7.0)[distance]
    if distance == 0:  # Relative major/minor
        return 1.0
    if distance == 1:  # Diagonal change
        return 3.0
    return (0.0, 1.0, 2.0, 4.0, 5.0, 6.0, 7.0)[distance] + 2.0


def tempo_gap_cost(gap):
    """Piecewise linear cost of a tempo gap in percent."""
    cost = TEMPO_COST_GOOD * min(gap, BPM_GOOD_PERCENT)
    if gap > BPM_GOOD_PERCENT:
        cost += TEMPO_COST_OK * (min(gap, BPM_OK_PERCENT) - BPM_GOOD_PERCENT)
    if gap > BPM_OK_PERCENT:
        cost += TEMPO_COST_BEYOND * (gap - BPM_OK_PERCENT)
    if gap > BPM_MAX_PERCENT:
        cost += TEMPO_COST_LIMIT
    return cost


def tempo_relation(bpm_a, bpm_b):
    """Returns (cost, gap in percent, signed change in percent) using the cheapest of 1x, 2x and 0.5x for b."""
    factors = (1.0, 2.0, 0.5) if ALLOW_HALF_DOUBLE else (1.0,)
    best = None
    for factor in factors:
        scaled = bpm_b * factor
        gap = abs(scaled - bpm_a) / min(bpm_a, scaled) * 100.0
        cost = tempo_gap_cost(gap) + (0.0 if factor == 1.0 else HALF_DOUBLE_PENALTY)
        if best is None or cost < best[0]:
            best = (cost, gap, (scaled - bpm_a) / bpm_a * 100.0)
    return best


def transition_cost(track_a, track_b):
    """Cost of playing track_b after track_a (lower is better)."""
    tempo, gap, signed = tempo_relation(track_a["bpm"], track_b["bpm"])
    cost = KEY_WEIGHT * key_cost(track_a["key"], track_b["key"]) + TEMPO_WEIGHT * tempo
    if gap <= BPM_OK_PERCENT:
        if gap > 0.0:
            cost -= VARIATION_BONUS
        if (TEMPO_TREND == "up" and signed < 0.0) or (TEMPO_TREND == "down" and signed > 0.0):
            cost += TREND_PENALTY
    return cost


def build_cost_matrix(tracks):
    """matrix[i][j] is the cost of playing track j directly after track i."""
    count = len(tracks)
    matrix = [[0.0] * count for _ in range(count)]
    for i in range(count):
        for j in range(count):
            if i != j:
                matrix[i][j] = transition_cost(tracks[i], tracks[j])
    return matrix


def path_cost(matrix, order):
    total = 0.0
    for k in range(len(order) - 1):
        total += matrix[order[k]][order[k + 1]]
    return total


def wave_target(position, count, waves, fast_first):
    """Target tempo rank (0 = slowest, 1 = fastest) of a position: triangle wave with 'waves' peaks."""
    x = position / float(max(1, count - 1))
    phase = (x * waves) % 1.0
    if x >= 1.0:
        phase = 1.0
    value = 1.0 - abs(2.0 * phase - 1.0)  # 0 at phase 0 and 1, 1 at phase 0.5
    return 1.0 - value if fast_first else value


def perceived_tempo_keys(tracks, fold_low=None):
    """
    Sort keys of the perceived tempo. With half/double time matching, 78 and 156 BPM feel alike, so
    all tempi are folded into ONE octave (x2 / x0.5) before they are ranked for the wave.
    The octave starts at fold_low (--fold-low) or, by default, at the largest empty gap of the
    tempi on the octave circle, so that no cluster of similar tempi is cut in two.
    """
    if not ALLOW_HALF_DOUBLE:
        return [track["bpm"] for track in tracks]
    fractions = [math.log2(track["bpm"]) % 1.0 for track in tracks]
    if fold_low:
        origin = math.log2(fold_low) % 1.0
    else:
        ordered = sorted(fractions)
        origin = ordered[0]
        widest = (ordered[0] + 1.0) - ordered[-1]  # Gap across the wrap-around
        for a, b in zip(ordered, ordered[1:]):
            if b - a > widest:
                widest = b - a
                origin = b
    return [(fraction - origin) % 1.0 for fraction in fractions]


def tempo_ranks(tracks):
    """Tempo rank of every track in 0..1 (ties share their average rank), based on the perceived tempo."""
    count = len(tracks)
    keys = perceived_tempo_keys(tracks, WAVE_FOLD_LOW)
    by_tempo = sorted(range(count), key=lambda k: keys[k])
    ranks = [0.0] * count
    k = 0
    while k < count:
        m = k
        while m + 1 < count and abs(keys[by_tempo[m + 1]] - keys[by_tempo[k]]) < 1e-9:
            m += 1
        for q in range(k, m + 1):
            ranks[by_tempo[q]] = (k + m) / 2.0 / max(1, count - 1)
        k = m + 1
    return ranks


def build_wave_matrix(tracks, waves, fast_first):
    """unary[t][p] is the cost of placing track t at position p (distance to the wave curve)."""
    count = len(tracks)
    ranks = tempo_ranks(tracks)
    targets = [wave_target(p, count, waves, fast_first) for p in range(count)]
    return [[WAVE_WEIGHT * abs(ranks[t] - targets[p]) for p in range(count)] for t in range(count)]


def total_cost(matrix, unary, order):
    total = path_cost(matrix, order)
    if unary:
        for position, track in enumerate(order):
            total += unary[track][position]
    return total


def swap_unary_delta(unary, order, i, j):
    return unary[order[j]][i] + unary[order[i]][j] - unary[order[i]][i] - unary[order[j]][j]


def insert_unary_delta(unary, order, i, j):
    moved = order[i]
    delta = unary[moved][j] - unary[moved][i]
    if i < j:
        for k in range(i + 1, j + 1):
            delta += unary[order[k]][k - 1] - unary[order[k]][k]
    else:
        for k in range(j, i):
            delta += unary[order[k]][k + 1] - unary[order[k]][k]
    return delta


def reverse_unary_delta(unary, order, i, j):
    delta = 0.0
    for k in range(i, j + 1):
        delta += unary[order[k]][i + j - k] - unary[order[k]][k]
    return delta


# --- Simulated Annealing ---------------------------------------------------
# All move functions return the change of the TOTAL COST (lower is better) and evaluate only
# the transitions that actually change. The matrix is asymmetric (key steps have a direction),
# so a reversed segment is evaluated edge by edge.

def swap_delta(matrix, order, i, j):
    """Swaps the tracks at positions i and j IN PLACE and returns the cost change."""
    last = len(order) - 1
    positions = {i - 1, i, j - 1, j}
    before = 0.0
    for p in positions:
        if 0 <= p < last:
            before += matrix[order[p]][order[p + 1]]
    order[i], order[j] = order[j], order[i]
    after = 0.0
    for p in positions:
        if 0 <= p < last:
            after += matrix[order[p]][order[p + 1]]
    return after - before


def insert_delta(matrix, order, i, j):
    """Cost change if the track at position i moved to final position j (nothing is modified)."""
    count = len(order)
    moved = order[i]
    left = order[i - 1] if i > 0 else -1
    right = order[i + 1] if i < count - 1 else -1

    delta = 0.0
    # Remove the track from its position
    if left >= 0:
        delta -= matrix[left][moved]
    if right >= 0:
        delta -= matrix[moved][right]
    if left >= 0 and right >= 0:
        delta += matrix[left][right]

    # Insert it at index j of the remaining list (rest[k] = order[k] for k < i, else order[k + 1])
    before_index = j - 1
    before = -1
    if before_index >= 0:
        before = order[before_index] if before_index < i else order[before_index + 1]
    after = -1
    if j < count - 1:
        after = order[j] if j < i else order[j + 1]
    if before >= 0 and after >= 0:
        delta -= matrix[before][after]
    if before >= 0:
        delta += matrix[before][moved]
    if after >= 0:
        delta += matrix[moved][after]
    return delta


def reverse_delta(matrix, order, i, j):
    """Cost change if the segment i..j (i < j) was reversed (nothing is modified)."""
    count = len(order)
    old = 0.0
    new = 0.0
    if i > 0:
        old += matrix[order[i - 1]][order[i]]
        new += matrix[order[i - 1]][order[j]]
    if j < count - 1:
        old += matrix[order[j]][order[j + 1]]
        new += matrix[order[i]][order[j + 1]]
    for k in range(i, j):
        old += matrix[order[k]][order[k + 1]]
        new += matrix[order[k + 1]][order[k]]
    return new - old


def anneal(job):
    """
    Runs one annealing pass. job = (matrix, unary, order, lo, hi, iterations, seed, run, label).
    unary is None or the position cost of the tempo wave (see build_wave_matrix).
    Only positions lo..hi may move (positions outside are pinned).
    Returns (best order, its cost, run, label).
    """
    matrix, unary, order, lo, hi, iterations, seed, run, label = job
    order = order[:]
    rng = random.Random(seed)
    current = total_cost(matrix, unary, order)
    best = current
    best_order = order[:]
    temp = SA_START_TEMP
    cooling = (SA_END_TEMP / SA_START_TEMP) ** (1.0 / iterations)

    for _ in range(iterations):
        temp *= cooling
        roll = rng.random()
        i = rng.randint(lo, hi)
        j = rng.randint(lo, hi)
        if i == j:
            continue

        if roll < 0.35:
            # Swap two tracks (applied in place, reverted if rejected)
            delta = swap_unary_delta(unary, order, i, j) if unary else 0.0
            delta += swap_delta(matrix, order, i, j)
            if delta <= 0.0 or rng.random() < math.exp(-delta / temp):
                current += delta
            else:
                order[i], order[j] = order[j], order[i]
        elif roll < 0.7:
            # Move one track to another position
            delta = insert_delta(matrix, order, i, j)
            if unary:
                delta += insert_unary_delta(unary, order, i, j)
            if delta <= 0.0 or rng.random() < math.exp(-delta / temp):
                order.insert(j, order.pop(i))
                current += delta
        else:
            # Reverse a segment (2-opt)
            if i > j:
                i, j = j, i
            delta = reverse_delta(matrix, order, i, j)
            if unary:
                delta += reverse_unary_delta(unary, order, i, j)
            if delta <= 0.0 or rng.random() < math.exp(-delta / temp):
                order[i:j + 1] = order[i:j + 1][::-1]
                current += delta

        if current < best - 1e-9:
            best = current
            best_order = order[:]

    return best_order, total_cost(matrix, unary, best_order), run, label


def print_run(result, restarts):
    _, cost, run, label = result
    print("  Run %d/%d done | cost %.1f%s" % (run, restarts, cost, "" if label is None else " | start %s" % label))


def optimize(tracks, first_index, last_index, restarts, iterations_override, seed, waves=0, wave_start="auto"):
    """Returns the optimized list of tracks. The restarts run in parallel."""
    count = len(tracks)
    if count < 2:
        return list(tracks)

    lo = 1 if first_index is not None else 0
    hi = count - 2 if last_index is not None else count - 1
    if hi - lo < 1:
        print("Nothing to optimize (fewer than two movable tracks).")
        return list(tracks)

    matrix = build_cost_matrix(tracks)
    iterations = iterations_override or max(SA_MIN_ITERATIONS, count * SA_ITERATIONS_PER_TRACK)
    rng = random.Random(seed)
    middle = [k for k in range(count) if k != first_index and k != last_index]

    # Wave phases: the restarts alternate between slow-first and fast-first in "auto" mode
    unaries = {}
    phases = {"auto": ("slow", "fast"), "slow": ("slow",), "fast": ("fast",)}[wave_start] if waves > 0 else (None,)
    for phase in phases:
        if phase is not None:
            unaries[phase] = build_wave_matrix(tracks, waves, phase == "fast")

    jobs = []
    for run in range(restarts):
        rng.shuffle(middle)
        order = ([first_index] if first_index is not None else []) + middle + \
                ([last_index] if last_index is not None else [])
        phase = phases[run % len(phases)]
        jobs.append((matrix, unaries.get(phase), order, lo, hi, iterations, rng.randrange(2 ** 31), run + 1, phase))

    workers = max(1, min(restarts, os.cpu_count() or 1))
    print("Optimizing %d tracks (%d restarts x %d steps, %d parallel, seed %d)..." %
          (count, restarts, iterations, workers, seed))
    if waves > 0:
        print("Tempo wave: %d peak(s), start: %s" % (waves, wave_start))

    results = []
    if workers == 1:
        for job in jobs:
            results.append(anneal(job))
            print_run(results[-1], restarts)
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(anneal, job) for job in jobs]
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                print_run(result, restarts)

    best_order, best_cost, _, best_label = min(results, key=lambda r: r[1])
    print("Best total cost: %.1f%s" % (best_cost, "" if best_label is None else " (starts %s)" % best_label))
    return [tracks[k] for k in best_order]


# --- Playlist file handling ------------------------------------------------

def read_playlist(path):
    """
    Reads an M3U/M3U8 file. The encoding is detected (UTF-8 first, then Windows-1252/Latin-1)
    and returned, so the output can use the same one.
    Returns (paths, extinf_by_path, meta_by_path, encoding, has_bom). meta_by_path holds the
    BPM and key of existing '# n | 8A | 128 BPM' comment lines (used if the tags are unusable).
    """
    with open(path, "rb") as handle:
        raw = handle.read()
    has_bom = raw.startswith(codecs.BOM_UTF8)
    try:
        text = raw.decode("utf-8-sig")
        encoding = "utf-8"
    except UnicodeDecodeError:
        try:
            text = raw.decode("cp1252")
            encoding = "cp1252"
        except UnicodeDecodeError:
            text = raw.decode("latin-1")
            encoding = "latin-1"

    paths = []
    seen = set()
    extinf = {}
    meta = {}
    pending = None
    pending_meta = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.upper().startswith("#EXTINF"):
            pending = line
            continue
        if line.startswith("#"):
            match = META_COMMENT_RE.match(line)
            if match:
                bpm = parse_bpm(match.group(2))
                key = parse_camelot(match.group(1))
                if bpm is not None and key is not None:
                    pending_meta = (bpm, key)
            continue
        if line not in seen:
            seen.add(line)
            paths.append(line)
            if pending:
                extinf[line] = pending
            if pending_meta:
                meta[line] = pending_meta
        pending = None
        pending_meta = None
    return paths, extinf, meta, encoding, has_bom


def rebase_path(entry, in_dir, out_dir):
    """Keeps relative entries valid if the output file lives in another directory."""
    if os.path.isabs(entry):
        return entry
    absolute = os.path.normpath(os.path.join(in_dir, entry))
    if os.path.normcase(os.path.abspath(in_dir)) == os.path.normcase(os.path.abspath(out_dir)):
        return entry
    try:
        return os.path.relpath(absolute, out_dir)
    except ValueError:  # Different drives on Windows
        return absolute


def write_playlist(path, entries, extinf, encoding, has_bom, in_dir, notes=None):
    """
    Writes an M3U file. 'notes' maps an entry to a plain ASCII text that is written as a comment
    line ('# ...') directly above the entry. Comment lines are ignored by Mixxx and other players.
    """
    out_dir = os.path.dirname(os.path.abspath(path))
    write_encoding = "utf-8-sig" if (encoding == "utf-8" and has_bom) else encoding
    with open(path, "w", encoding=write_encoding) as handle:
        handle.write("#EXTM3U\n")
        for entry in entries:
            if notes and entry in notes:
                handle.write("# " + notes[entry] + "\n")
            if entry in extinf:
                handle.write(extinf[entry] + "\n")
            handle.write(rebase_path(entry, in_dir, out_dir) + "\n")


def default_output_path(input_path):
    stem, extension = os.path.splitext(input_path)
    return stem + "_sorted" + extension


def unsorted_output_path(output_path):
    stem, extension = os.path.splitext(output_path)
    if stem.endswith("_sorted"):
        stem = stem[:-len("_sorted")]
    return stem + "_unsorted" + extension


# --- Main ------------------------------------------------------------------

def find_pinned(entries, text, label):
    """Finds the single entry whose path contains 'text' (case-insensitive). Exits on 0 or >1 hits."""
    needle = text.lower()
    hits = [entry for entry in entries if needle in entry.lower()]
    if not hits:
        print("Error: --%s '%s' matches no track in the playlist." % (label, text))
        sys.exit(2)
    if len(hits) > 1:
        print("Error: --%s '%s' is ambiguous, it matches:" % (label, text))
        for hit in hits:
            print("  " + hit)
        sys.exit(2)
    return hits[0]


def format_key(key):
    return "%d%s" % (key[0], key[1])


def weak_reasons(track_a, track_b):
    """Returns the reasons why the transition a -> b is weak (empty list if it is fine)."""
    reasons = []
    _, gap, _ = tempo_relation(track_a["bpm"], track_b["bpm"])
    if key_cost(track_a["key"], track_b["key"]) >= KEY_CLASH_COST:
        reasons.append("key %s -> %s" % (format_key(track_a["key"]), format_key(track_b["key"])))
    if gap > BPM_MAX_PERCENT:
        reasons.append("tempo gap %.1f%% (%g -> %g BPM, above the %.0f%% limit)" %
                       (gap, track_a["bpm"], track_b["bpm"], BPM_MAX_PERCENT))
    elif gap > BPM_OK_PERCENT:
        reasons.append("tempo gap %.1f%% (%g -> %g BPM)" % (gap, track_a["bpm"], track_b["bpm"]))
    return reasons


def count_weak(tracks):
    return sum(1 for k in range(len(tracks) - 1) if weak_reasons(tracks[k], tracks[k + 1]))


def describe_weak_transitions(tracks):
    """Prints transitions that are not harmonically compatible or exceed the OK tempo window."""
    weak = []
    for k in range(len(tracks) - 1):
        reasons = weak_reasons(tracks[k], tracks[k + 1])
        if reasons:
            weak.append((k + 1, tracks[k], tracks[k + 1], reasons))
    print("Weak transitions: %d of %d" % (len(weak), max(0, len(tracks) - 1)))
    for position, a, b, reasons in weak[:15]:
        print("  #%d %s -> %s: %s" % (position, os.path.basename(a["path"]), os.path.basename(b["path"]),
                                      ", ".join(reasons)))
    if len(weak) > 15:
        print("  ... and %d more" % (len(weak) - 15))


def build_notes(sorted_tracks, unsorted):
    """Comment texts for the output playlists: key, tempo and weak transitions per track."""
    notes = {}
    for k, track in enumerate(sorted_tracks):
        text = "%d | %s | %g BPM" % (k + 1, format_key(track["key"]), track["bpm"])
        if k > 0:
            reasons = weak_reasons(sorted_tracks[k - 1], track)
            if reasons:
                text += " | WEAK transition from previous: " + ", ".join(reasons)
        notes[track["path"]] = text
    for entry, problem, bpm, key in unsorted:
        text = "not optimized: " + problem
        known = []
        if key is not None:
            known.append(format_key(key))
        if bpm is not None:
            known.append("%g BPM" % bpm)
        if known:
            text += " | known: " + ", ".join(known)
        notes[entry] = text
    return notes


def parse_arguments():
    parser = argparse.ArgumentParser(description="Harmonic playlist optimizer (Camelot Wheel + tempo).")
    parser.add_argument("input", help="Input playlist (.m3u / .m3u8)")
    parser.add_argument("output", nargs="?", help="Output playlist (default: <input>_sorted.<ext>)")
    parser.add_argument("--unsorted", choices=UNSORTED_MODES, default="separate",
                        help="Tracks that cannot be optimized: 'separate' = second playlist (default), "
                             "'append' = append to the sorted playlist, 'omit' = leave out")
    parser.add_argument("--first", metavar="TEXT", help="Pin the track whose path contains TEXT to the start")
    parser.add_argument("--last", metavar="TEXT", help="Pin the track whose path contains TEXT to the end")
    parser.add_argument("--trend", choices=("none", "up", "down"), default=None,
                        help="Prefer rising ('up') or falling ('down') tempo (default: %s)" % TEMPO_TREND)
    parser.add_argument("--key-weight", type=float, default=KEY_WEIGHT,
                        help="Weight of the key cost (default: %g). Higher = key matters more" % KEY_WEIGHT)
    parser.add_argument("--tempo-weight", type=float, default=TEMPO_WEIGHT,
                        help="Weight of the tempo cost (default: %g). Higher = tempo matters more" % TEMPO_WEIGHT)
    parser.add_argument("--waves", type=int, default=0, metavar="N",
                        help="Tempo waves: N fast peaks over the playlist (2 = slow-fast-slow-fast-slow). Default: off")
    parser.add_argument("--wave-start", choices=("auto", "slow", "fast"), default="auto",
                        help="Start with a slow or fast section; 'auto' lets the optimizer pick the better one")
    parser.add_argument("--wave-weight", type=float, default=WAVE_WEIGHT,
                        help="How strictly the wave is followed (default: %g). Higher = stricter" % WAVE_WEIGHT)
    parser.add_argument("--no-halftime", action="store_true", help="Do not treat half/double time as a tempo match")
    parser.add_argument("--halftime-penalty", type=float, default=HALF_DOUBLE_PENALTY,
                        help="Extra cost of a half/double time transition (default: %g)" % HALF_DOUBLE_PENALTY)
    parser.add_argument("--fold-low", type=float, default=None, metavar="BPM",
                        help="Wave: fold all tempi into the octave BPM..2*BPM (default: automatic)")
    parser.add_argument("--restarts", type=int, default=SA_RESTARTS, help="Independent optimization runs")
    parser.add_argument("--iterations", type=int, default=0, help="Steps per run (default: depends on playlist size)")
    parser.add_argument("--seed", type=int, default=None, help="Random seed for reproducible results")
    parser.add_argument("--no-comments", action="store_true",
                        help="Do not write key/tempo comment lines ('# 8A | 128 BPM') into the playlists")
    return parser.parse_args()


def main():
    global TEMPO_TREND, KEY_WEIGHT, TEMPO_WEIGHT, ALLOW_HALF_DOUBLE, WAVE_WEIGHT, HALF_DOUBLE_PENALTY, WAVE_FOLD_LOW
    args = parse_arguments()
    if args.trend:
        TEMPO_TREND = args.trend
    KEY_WEIGHT = args.key_weight
    TEMPO_WEIGHT = args.tempo_weight
    ALLOW_HALF_DOUBLE = not args.no_halftime
    WAVE_WEIGHT = args.wave_weight
    HALF_DOUBLE_PENALTY = args.halftime_penalty
    WAVE_FOLD_LOW = args.fold_low
    if args.waves < 0:
        print("Error: --waves must not be negative.")
        sys.exit(2)
    output_path = args.output or default_output_path(args.input)
    seed = args.seed if args.seed is not None else int(time.time()) % 1000000

    in_dir = os.path.dirname(os.path.abspath(args.input))

    # 1. Read playlist
    try:
        entries, extinf, meta, encoding, has_bom = read_playlist(args.input)
    except FileNotFoundError:
        print("Error: Input file '%s' not found." % args.input)
        sys.exit(1)
    print("Read %d unique tracks (encoding: %s)." % (len(entries), encoding))

    # 2. Read tags
    sortable = []
    unsorted = []
    for entry in entries:
        abs_path = entry if os.path.isabs(entry) else os.path.normpath(os.path.join(in_dir, entry))
        bpm, key, problem = read_track_metadata(abs_path)
        if problem is not None and entry in meta:
            # Tags are unusable, but the playlist already carries BPM and key as a comment line
            bpm, key = meta[entry]
            problem = None
        if problem is None:
            sortable.append({"path": entry, "bpm": bpm, "key": key})
        else:
            unsorted.append((entry, problem, bpm, key))
    print("Optimizable: %d | not optimizable: %d" % (len(sortable), len(unsorted)))
    if not sortable:
        print("Error: No track has a usable BPM and Camelot key tag.")
        sys.exit(1)

    # 3. Resolve pinned tracks
    first_index = None
    last_index = None
    sortable_paths = [track["path"] for track in sortable]
    for label, text in (("first", args.first), ("last", args.last)):
        if not text:
            continue
        hit = find_pinned(entries, text, label)
        if hit not in sortable_paths:
            print("Warning: --%s track has no usable tags and cannot be pinned: %s" % (label, hit))
            continue
        if label == "first":
            first_index = sortable_paths.index(hit)
        else:
            last_index = sortable_paths.index(hit)
    if first_index is not None and first_index == last_index:
        print("Error: --first and --last point to the same track.")
        sys.exit(2)

    # 4. Optimize
    print("Input order: %d weak transitions (cost %.1f)" %
          (count_weak(sortable), path_cost(build_cost_matrix(sortable), list(range(len(sortable))))))
    sorted_tracks = optimize(sortable, first_index, last_index, max(1, args.restarts), args.iterations, seed,
                              args.waves, args.wave_start)
    describe_weak_transitions(sorted_tracks)

    # 5. Write output
    sorted_entries = [track["path"] for track in sorted_tracks]
    unsorted_entries = [item[0] for item in unsorted]
    notes = None if args.no_comments else build_notes(sorted_tracks, unsorted)
    try:
        if args.unsorted == "append":
            write_playlist(output_path, sorted_entries + unsorted_entries, extinf, encoding, has_bom, in_dir, notes)
        else:
            write_playlist(output_path, sorted_entries, extinf, encoding, has_bom, in_dir, notes)
        print("Optimized playlist saved to: '%s'" % output_path)

        if unsorted and args.unsorted == "separate":
            unsorted_path = unsorted_output_path(output_path)
            write_playlist(unsorted_path, unsorted_entries, extinf, encoding, has_bom, in_dir, notes)
            print("Not optimized tracks saved to: '%s'" % unsorted_path)
    except OSError as exc:
        print("Error writing output: %s" % exc)
        sys.exit(1)

    if unsorted:
        action = {"separate": "second playlist", "append": "appended at the end", "omit": "omitted"}[args.unsorted]
        print("\nNot optimized tracks (%s):" % action)
        for entry, problem, _, _ in unsorted:
            print("  %s: %s" % (os.path.basename(entry), problem))


if __name__ == "__main__":
    main()
