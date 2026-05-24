# apple-music-to-koito

Convert an Apple Music `.musiclibrary` into [Koito](https://koito.io/)-importable JSON files in Spotify Extended Streaming History format.

Limitations detailed [below](#limitations) - this system is... OK.

## Usage

```sh
python3 apple-music-to-koito.py
```

Default behavior:

- read `./input/Music Library.musiclibrary/Library.musicdb`
- write yearly JSON files to `output/`

Or pass a specific library package or raw `Library.musicdb` file:

```sh
python3 apple-music-to-koito.py "/path/to/Music Library.musiclibrary"
python3 apple-music-to-koito.py "/path/to/Library.musicdb"
```

For this repo, put local Apple Music exports under `input/`.

Output goes to `output/Streaming_History_Audio_<year>_0.json`.

## Notes

- No Python dependencies needed.
- Uses macOS `openssl` to decrypt Apple Music's partially encrypted `Library.musicdb` payload.
- Timestamps are deterministic for stable reruns.
- `ms_played` comes from track duration, which preserves Koito's listening-time stats.
- Emitted listen timestamps ignore known-bad post-2020 Apple Music play dates and fall back to `2016-07-09` as final trusted last-played date.

## Limitations

- Apple Music library data exposes aggregate play stats, not true per-play events. For a track with `play_count = N`, this tool emits `N` synthetic listens spread between `date_added` and `last_played`.
- Tracks with a play count but no `last_played` timestamp are skipped.
- Playlist/import support is intentionally out of scope here; this only generates Koito history import files.
