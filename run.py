import argparse
import json
import os
import pprint
import subprocess
import time

import yaml

"""
Example of YAML input:
---
-
  - 'england_englishness'
  - '53:44'
-
  - 'op_barbarossa'
  - '54:58'
-
  - 'biggest_qs_1'
  - '56:42'
-
  - 'biggest_qs_2'
  - '59:56'
-
  - 'agatha_christie'
  - '53:13'
-
  - 'how_pms_fall'
  - '1:05:39'
-
  - 'first_fascist'
  - '59:50'
-
  - 'watergate_1'
  - '45:17'
-
  - 'watergate_2'
  - '48:02'
...
"""

SAMPLE_RATE = 48000          # pw-record resamples to this; N seconds == N*SAMPLE_RATE samples
LOUDNORM_TARGET_LUFS = -12   # EBU R128 integrated-loudness target; less negative == louder
LOUDNORM_PEAK_DBTP = -1.0    # true-peak ceiling; 1 dB below full scale avoids post-encode clipping

def zsh(cmd: str, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, shell=True, executable='/usr/bin/zsh', text=True,
        check=check, capture_output=capture,
    )

def get_time_in_seconds(time_str: str) -> int:
    time_str_split = time_str.split(':')
    if len(time_str_split) == 1:
        return int(time_str_split[0])
    if len(time_str_split) == 2:
        return (
            60*int(time_str_split[0]) +
            int(time_str_split[1])
        )
    if len(time_str_split) == 3:
        return (
            3600*int(time_str_split[0]) +
            60*int(time_str_split[1]) +
            int(time_str_split[2])
        )
    raise ValueError

def parse_tracks(tracks) -> list[tuple[str, int]]:
    """Validate the YAML and resolve each duration to seconds, before any recording starts."""
    parsed = []
    for track_info in tracks:
        if not (len(track_info) == 2):
            print('Malformed input:')
            pprint.pp(track_info)
            raise ValueError
        title, time_str = track_info
        parsed.append((title, get_time_in_seconds(time_str)))
    return parsed

def probe_duration_seconds(path: str) -> float:
    """Duration in seconds that ffmpeg will actually read from `path`, via ffprobe.

    Used instead of the stdlib wave module: wave reads WAV's 32-bit size fields literally,
    so a session past WAV's ~4 GiB / ~6 h ceiling (whose header fields saturate at
    0xFFFFFFFF) is reported as truncated even when complete. ffprobe goes through the same
    libavformat demuxer the encode step uses — which treats the saturated size as
    read-to-EOF — so it measures the length that is actually sliceable, header regardless.
    """
    result = zsh(
        f'ffprobe -v error -show_entries format=duration '
        f'-of default=noprint_wrappers=1:nokey=1 {path}',
        check=False, capture=True,
    )
    text = result.stdout.strip()
    if result.returncode != 0 or text == '' or text == 'N/A':
        raise RuntimeError(f'No valid session recording at {path}: {result.stderr.strip()}')
    return float(text)

def assert_recording_complete(path: str, expected_seconds: int) -> None:
    """Verify the session recording is intact and long enough before it is split.

    encode_all slices this one file by time offset, so a short or missing recording (e.g.
    the sink suspended partway through) would send the later tracks' -ss offsets past the
    end of the file and silently emit empty or truncated MP3s.
    """
    duration = probe_duration_seconds(path)
    # Tolerance absorbs float rounding in ffprobe's duration vs. the exact integer sample
    # count recorded; a genuinely short (e.g. suspended) recording falls short by far more.
    if duration < expected_seconds - 1.0:
        raise RuntimeError(
            f'Session recording at {path} is short: {duration:.1f} s < {expected_seconds} s expected.'
        )

def countdown() -> None:
    print('Starting sequence...')
    zsh('notify-send Get ready...')
    for i in range(5):
        time.sleep(1.)
        zsh(f'notify-send {5-i}...')
    time.sleep(1.)
    zsh('notify-send Starting!')

def record_continuous(total_seconds: int, wav_path: str) -> None:
    # stream.capture.sink=true binds to the default sink's monitor (its output); targeting
    # the "<sink>.monitor" name instead silently falls back to the mic. Stopping by fixed
    # sample count (not killing) lets pw-record finalize the WAV header; it exits nonzero on
    # this stop, hence check=False.
    zsh(
        f'pw-record --rate {SAMPLE_RATE} -n {total_seconds*SAMPLE_RATE} '
        f'-P stream.capture.sink=true {wav_path}',
        check=False,
    )

def measure_loudnorm(full_wav: str, start_s: int, dur_s: int) -> dict:
    """First loudnorm pass: measure a segment's loudness.

    Two passes (measure, then apply as a single linear gain) are used instead of one-pass
    loudnorm because one-pass is dynamic (time-varying gain, i.e. compression); the linear
    second pass is more faithful and reproducible.
    """
    result = zsh(
        f'ffmpeg -hide_banner -nostats -ss {start_s} -t {dur_s} -i {full_wav} '
        f'-af loudnorm=I={LOUDNORM_TARGET_LUFS}:TP={LOUDNORM_PEAK_DBTP}:print_format=json '
        f'-f null -',
        capture=True,
    )
    text = result.stderr
    return json.loads(text[text.index('{'):text.rindex('}') + 1])

def encode_track(full_wav: str, start_s: int, dur_s: int, out_mp3: str, measured: dict) -> None:
    """Second loudnorm pass + MP3 encode of one [start_s, start_s+dur_s) segment.

    linear=true applies a single gain to hit the target from the measured values. The output
    -ar is explicit because loudnorm runs its true-peak stage at 192 kHz, which libmp3lame
    can't take; without it the encode would fail or silently resample.
    """
    loudnorm = (
        f'loudnorm=I={LOUDNORM_TARGET_LUFS}:TP={LOUDNORM_PEAK_DBTP}:linear=true'
        f":measured_I={measured['input_i']}:measured_TP={measured['input_tp']}"
        f":measured_LRA={measured['input_lra']}:measured_thresh={measured['input_thresh']}"
        f":offset={measured['target_offset']}"
    )
    zsh(
        f'ffmpeg -hide_banner -y -ss {start_s} -t {dur_s} -i {full_wav} '
        f'-af {loudnorm} -ar {SAMPLE_RATE} '
        f'-codec:a libmp3lame -q:a 0 -joint_stereo 1 -id3v2_version 3 {out_mp3}',
    )

def encode_all(parsed: list[tuple[str, int]], full_wav: str, out_dir: str, idx_min: int) -> None:
    start_s = 0
    for i, (title, dur_s) in enumerate(parsed):
        out_mp3 = f'{out_dir}/{(i+idx_min):04}_{title}.mp3'
        print(f'Track {i+idx_min:04} {title}: [{start_s}, {start_s+dur_s}) s -> {out_mp3}')
        measured = measure_loudnorm(full_wav, start_s, dur_s)
        encode_track(full_wav, start_s, dur_s, out_mp3, measured)
        start_s += dur_s

def main(args):
    os.makedirs(args.out_dir, exist_ok=True)
    tracks = None
    with open(args.tracks_yaml, 'r') as tracks_yaml_file_obj:
        tracks = yaml.safe_load(tracks_yaml_file_obj)
    pprint.pp(tracks)
    parsed = parse_tracks(tracks)
    total_seconds = sum(dur_s for _, dur_s in parsed)

    # No volume handling: the sink monitor is pre-volume, so the sink's level has no effect
    # on the recording (you might otherwise expect to crank it to full scale).
    sink_name = zsh('pactl get-default-sink', capture=True).stdout.strip()
    print(f'Recording from default sink: {sink_name} ({total_seconds} s total)')

    countdown()

    # Record the whole session in one continuous stream, then split by sample offset. A
    # per-track pw-record would restart each track, dropping ~20 ms at every boundary and
    # letting the capture drift behind a continuous source; one stream avoids both.
    full_wav = f'{args.out_dir}/__session.wav'
    print('Recording...')
    record_continuous(total_seconds, full_wav)
    assert_recording_complete(full_wav, expected_seconds=total_seconds)

    print('Splitting, normalizing, and encoding to mp3...')
    encode_all(parsed, full_wav, args.out_dir, args.idx_min)

    os.remove(full_wav)
    print('All Done.')

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--tracks_yaml', required=True)
    parser.add_argument('--out_dir',     required=True)
    parser.add_argument('--idx_min', type=int, default=1)
    args = parser.parse_args()
    main(args)
