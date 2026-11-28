# Harmonic Playlist Optimizer

This tool optimizes the order of an M3U playlist based on harmonic mixing rules (Camelot Wheel) and tempo. Unlike simple sorting, it uses Simulated Annealing to optimize the flow of the entire playlist. Optionally it shapes the tempo into waves (slow, fast, slow, fast, slow).

## Requirements

1. **Python 3.x** (the `python` command, or the `py` launcher, must be available on your PATH).
2. The **`mutagen`** library for reading tags: `pip install mutagen`

## Tagging Requirements

BPM and Camelot key are read from the audio file tags. MP3 (ID3), FLAC/OGG/Opus (Vorbis comments) and M4A are supported.

| Data              | Tag Location                                              | Format/Rule                                       |
| ----------------- | --------------------------------------------------------- | ------------------------------------------------- |
| **BPM** (Tempo)   | `TBPM` or `TXXX:BPM` (MP3), `bpm` (Vorbis), `tmpo` (M4A)  | A number, decimals are allowed (e.g. `128` or `127.9`). |
| **Key** (Camelot) | `COMM` (Comment), `TKEY`, `TXXX:KEY` (MP3), `initialkey`/`comment` (Vorbis) | Must be the first word (e.g. `8A`, `8A - Energy 6`). |

**Fallback:** If a file has no usable tags (or cannot be found) but the playlist already contains a comment line of this tool for it (`# 12 | 8A | 120 BPM`, see Output), BPM and key are taken from that line. This makes it possible to re-sort an already sorted playlist, or one that was exported from another machine.

Tracks without usable tags and without such a comment line are **not optimized**, see below.

## Usage

1. Export the playlist from Mixxx (right-click the playlist, export as M3U).
2. Double-click **`_sort.bat`** and enter the path, **or drag & drop** the exported file onto `_sort.bat`.
3. Import the sorted playlist (`MyPartyMix_sorted.m3u`) back into Mixxx.

`playlist-sorter.py` is expected **next to `_sort.bat`**. Without the batch file:

```powershell
python playlist-sorter.py "MyPartyMix.m3u" "MyPartyMix_sorted.m3u" --unsorted separate
```

Examples:

```powershell
# Two tempo waves: slow, fast, slow, fast, slow
python playlist-sorter.py "MyPartyMix.m3u" --waves 2

# Opener and closer fixed, tempo matters twice as much as the key
python playlist-sorter.py "MyPartyMix.m3u" --first "Opener" --last "Closer" --tempo-weight 2
```

### Tracks that cannot be optimized

Tracks with missing or unusable tags (and missing or unreadable files) are never silently dropped. Choose what happens with them (`UNSORTED_MODE` in `_sort.bat`, or `--unsorted`):

| Mode | Result |
| --- | --- |
| `separate` (default) | A second playlist `MyPartyMix_unsorted.m3u` with these tracks in their original order. |
| `append` | They are appended to the end of the sorted playlist. |
| `omit` | They are left out. |

In every mode the console lists each affected track with the reason.

### Options

| Option | Description |
| --- | --- |
| `--unsorted separate\|append\|omit` | See above. |
| `--first TEXT` / `--last TEXT` | Pin the track whose path contains `TEXT` to the start / end (e.g. the opener and the closer of a set). Without them, the optimizer chooses the order completely freely. |
| `--key-weight X` | Weight of the key cost (default 1). Higher means the key matters more. |
| `--tempo-weight X` | Weight of the tempo cost (default 1). Higher means the tempo matters more. |
| `--no-halftime` | Do not treat half/double time as a tempo match (also disables the folding of the wave, see below). |
| `--halftime-penalty X` | Extra cost of a half/double time transition (default 0). |
| `--waves N` | Tempo waves: N fast peaks over the playlist. `2` gives slow, fast, slow, fast, slow. Default: off. |
| `--wave-start auto\|slow\|fast` | Start with a slow or a fast section. `auto` (default) lets the optimizer pick the better one. |
| `--wave-weight X` | How strictly the wave is followed (default 3). Higher means a stricter wave, but more weak transitions. |
| `--fold-low BPM` | Wave only: fold all tempi into the octave `BPM` to `2 * BPM` (default: automatic). |
| `--trend up\|down` | Prefer rising or falling tempo (a small penalty for the other direction). Not meant to be combined with `--waves`. |
| `--restarts N` | Independent optimization runs, the best one wins (default 8). The runs use all CPU cores in parallel. |
| `--iterations N` | Steps per run (default: depends on the playlist size). More steps give more stable results between runs. |
| `--seed N` | Fixed random seed for reproducible results. |
| `--no-comments` | Do not write the key/tempo comment lines (see Output). |

`_sort.bat` passes additional arguments from its `EXTRA_ARGS` line.

### Output

The optimized playlist is created in the same directory as the input, using the suffix `_sorted`. The file encoding (UTF-8 or Windows-1252/Latin-1) is detected and kept, so paths with umlauts stay intact. `#EXTINF` lines are preserved, relative paths are adjusted if the output is written to another directory.

The console shows the number of weak transitions of the input order, the cost of every run, the best total cost, and the weak transitions of the result.

**Comment lines:** Every track gets a comment line above it with its position, Camelot key and BPM. Weak transitions are marked, tracks that were not optimized carry the reason:

```
# 12 | 8A | 120 BPM
../music/Track_12.mp3
# 13 | 9B | 95.4 BPM | WEAK transition from previous: key 8A -> 9B, tempo gap 26.0% (120 -> 95.4 BPM)
../music/Track_13.mp3
```

Mixxx skips lines starting with `#` when importing, so the comments are harmless there. They are only visible in a text editor (Mixxx does not display them). Use `--no-comments` to switch them off.

## Optimization Logic

1. **Cost matrix:** Every possible transition between two tracks gets a cost once (lower is better). The matrix is asymmetric, because key steps have a direction (for example +7 on the wheel is a semitone up).
2. **Initialization:** The order is shuffled randomly (pinned tracks stay in place).
3. **Moves:** Each step swaps two tracks, moves one track, or reverses a segment. Only the changed transitions are re-evaluated, so a step is very cheap.
4. **Acceptance:** Better orders are kept. Worse ones are accepted with a probability that shrinks with the "temperature", which avoids dead ends.
5. **Restarts:** Several independent runs (in parallel), the best result is kept.

### Cost Criteria

The cost of one transition is `key weight * key cost + tempo weight * tempo cost`.

| Rule | Description | Default |
| --- | --- | --- |
| **Key cost** | Camelot Wheel step from track A to track B. Same key: 0. Plus/minus 1 hour, or relative major/minor (A and B at the same number): 1. Plus/minus 2 hours (energy boost): 2. Plus 7 hours (one semitone up): 3. Diagonal change (A/B and 1 hour): 3. Everything else is a clash with 4 to 9. | 0 to 9 |
| **Tempo cost** | **Relative** tempo gap in percent, symmetric, growing in three sections. Half/double time counts as a match (70 vs 140 BPM = 0 %). | 0.25 per % up to 4 %, 0.5 per % up to 8 %, 1.0 per % above |
| **Tempo limit** | A gap above 30 % gets a massive extra cost. | +100 |
| **Half/double time** | Extra cost when a half/double relation is used. | 0 |
| **Variation bonus** | Small bonus for a slightly different tempo instead of exactly identical BPM (inside the 8 % window). | -0.1 |

A transition is marked as **weak** if the key cost is 4 or more, or the tempo gap is above 8 %.

The tempo limits are conservative on purpose. `midiAutoDJ` switches from beatmatching to a simple fade above its `pitchLimit` (default 40 BPM), so it can handle much larger gaps. To allow wider tempo steps, raise `BPM_GOOD_PERCENT` and `BPM_OK_PERCENT` at the top of `playlist-sorter.py`. All values are constants there.

### Half/double time

70 and 140 BPM are treated as the same tempo, because `midiAutoDJ` can mix them (two bars of the fast track fit into one bar of the slow track). The gap is always calculated against the best of 1x, 2x and 0.5x. For example, 75 to 140 BPM counts as a gap of 7.1 % (150 vs 140), which is the pitch change that would be needed. Other ratios such as 3:2 are not treated as a match.

### Tempo waves

With `--waves N` the playlist gets a target curve over its positions (a triangle wave with N fast peaks). Every track is compared to the curve by its tempo **rank** (slowest track = 0, fastest = 1), not by its BPM, so the wave works for any BPM range. The distance to the curve is added to the cost (`--wave-weight`).

If half/double time is on, tempi are folded into one octave before they are ranked, so that 78 and 156 BPM have the same rank. By default the octave starts at the largest empty gap between the tempo clusters, so that no cluster is split. `--fold-low` sets the start manually.

With `--wave-start auto`, the restarts alternate between a slow start and a fast start, and the cheaper result wins. A stricter wave (`--wave-weight`) costs transition quality, so check the number of weak transitions in the console output.

## Performance Tuning

Edit the "Simulated Annealing Settings" at the top of `playlist-sorter.py`, or use the command line options:

- **SA_ITERATIONS_PER_TRACK / SA_MIN_ITERATIONS**: Steps per run and track. The temperature is tied to the step count, so every run cools completely, whatever you choose.
- **SA_RESTARTS**: More restarts give more reliable results for long playlists. The restarts run in parallel, so up to your number of CPU cores they cost no extra time.
- Results differ slightly from run to run. For the best result, increase `--iterations` (for example to 600000), or fix `--seed` for reproducible results.
