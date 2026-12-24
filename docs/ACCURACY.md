# Accuracy

What AudioFP finds, what it misses, when it reports something that isn't there, and what you can do about each.

## Measurements

The benchmark is part of the repository. It cuts short clips out of a library, damages them and searches for them. A clip counts as found only if the right recording comes first, at the right position (within a quarter of a second).

| The clip | 3 s, generated | 5 s, generated | 3 s, voices | 5 s, voices |
|---|---|---|---|---|
| Clean | 99% | 100% | 100% | 100% |
| Noise, 10 dB below the speech | 99% | 100% | 99% | 100% |
| Noise, 5 dB below | 98% | 100% | 99% | 100% |
| Noise as loud as the speech | 73% | 98% | 95% | 100% |
| Phone line | 98% | 100% | 99% | 100% |
| Phone line with noise | 93% | 100% | 95% | 100% |
| One loud click | 100% | 100% | 100% | 100% |
| MP3 at 32 kbit/s | 100% | 100% | 100% | 100% |
| Opus at 12 kbit/s | 99% | 100% | 98% | 100% |

Each cell is 120 searches. "Generated" is speech-like sound and music that the benchmark makes up itself, with 36 minutes in the library. "Voices" is text read by two synthetic voices, with 51 minutes in the library. Neither is a real recording of real people in a real room, so measure with your own audio before you rely on it:

```bash
python benchmarks/accuracy.py                            # the generated half of the table
python benchmarks/accuracy.py --corpus ./my-recordings   # yours: 20 or more files, a minute or longer each
```

It prints the same table for your recordings, along with the false alarms described below.

The second part of the benchmark plays known prompts of 3 to 7 seconds inside phone calls and searches for them with the whole call. It found all 1,406 of them, including prompts four times quieter than the conversation (12 dB) and calls with a loud click in them, with 3 false reports. Positions are off by about 0.02 seconds.

Version 2.0 did one half of the same test, with these results for clips of 3 seconds:

| The clip | 2.0, generated | 3.0, generated | 2.0, voices | 3.0, voices |
|---|---|---|---|---|
| Clean | 87% | 100% | 100% | 100% |
| Noise as loud as the speech | 37% | 68% | 75% | 93% |
| Phone line with noise | 55% | 95% | 83% | 93% |
| One loud click | 0% | 100% | 0% | 100% |

It found 323 of 716 prompts in calls, version 3.0 found all of them. False alarms with the synthetic voices went up a little, from 0.4% to 1.1%.

## False alarms

The benchmark also searches for clips that aren't in the library, by the same voices. About one search in a hundred reports a match anyway, at a score of 12 or a little more. They come from short stretches that really are the same, such as a word a synthetic voice always says in the same way.

More audio means more chances for that. This is how often it happens in a library of 40 hours, with three values for `min_score`. The default is 12.

| Clips that are not in the library | min_score 12 | 14 | 18 |
|---|---|---|---|
| Speech, 3 s | 1.7% | 1.7% | 0% |
| Speech, 5 s | 3.3% | 0% | 0% |
| Speech, 20 s | 10% | 1.7% | 0% |
| Music, 3 s | 3.3% | 0% | 0% |
| Music, 5 s | 1.7% | 1.7% | 0% |
| Music, 20 s | 5% | 1.7% | 0% |

With a `min_score` of 12, the clips that are in this library are found as often as this: 88% of speech clips of 3 seconds, 96% at 5 seconds, all at 20 seconds, and all of the music.

So 12 is right for a set of prompts or a small library. For tens of hours and more, 14 is a better start, and 18 if a wrong match costs you more than a missed one.

## What the score means

```text
1. Hold music  [strong]  score 47, confidence 100%
```

The score adds up evidence over time. The clip is divided into half-second steps. A step in which the clip and the track agree earns up to 5 points, and a step in which they don't costs 1. One loud coincidence can't get far, because it only ever fills one or two steps. Real matches keep earning for as long as they last.

| Score | Label | How to read it |
|---|---|---|
| 12 to 14 | `weak` | Probably right in a small library. Listen to it. |
| 14 to 25 | `likely` | Right, except once in a while in a big library |
| 25 and up | `strong` | The same recording |

A clean match earns about 9 points per second, so 3 seconds reach about 25 and noise lowers that. `confidence` is the share of the matched stretch that agrees. It says how clean the match is, not how likely.

## Changing it

These take effect at once and don't touch the library. Set them for one search, for the server on the Settings page, or as an environment variable.

| Problem | Change |
|---|---|
| Wrong matches | `min_score` to 14 or 18. Use longer clips, they separate better. |
| Clips of 1 to 2 seconds are not found | `min_score` to 8. In a test with clean clips of 1.5 seconds that raised the number found from 19 to 47 of 60, and at 1 second from none to 22. Expect more wrong matches, so search a small library or a tag. |
| Searches should be faster and the audio is clean | `query_shifts` to 1. Takes about half the time. In noise as loud as the clip it found 60 of 80 instead of 79. |
| Too many or too few places in one track | `max_occurrences_per_track` |

One setting that changes the fingerprints is worth knowing about: `fan_value` at 6 instead of 10 makes the database 40% smaller. In a test with 3 second clips in noise as loud as the clip it found 133 of 150, against 135 with the default. After changing it, run `audiofp reindex`.

The other fingerprint settings are best left alone. More pairs (`fan_value` 15) and a smaller window (`peak_neighborhood_bins` 25 to 30) made the database bigger and found about the same. A lower `peak_threshold` (0.05) found clearly less, because it lets the noise in.

Run the benchmark with `--set name=value` to see what a change does before you commit to it.

## What it can't find

- Other versions of the same thing: another take, a cover, the same words said again.
- Audio that was sped up, slowed down or changed in pitch. Half a percent is no problem, at 1 percent more than half of the clips are missed, at 2 percent all of them.
- Clips of a second or less, and clips that are silence or a steady tone.
- A prompt that is buried under louder speech for its whole length.

If something should be found and isn't, [Troubleshooting](TROUBLESHOOTING.md#no-match-found) has a checklist.
