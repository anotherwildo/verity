"""Splitting single-file album images by their cue sheet."""
import os
import shutil
import subprocess
import sys
import wave

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_verity import build_ar_response  # noqa: E402
from verity import accuraterip as ar  # noqa: E402
from verity import cuesplit as cs  # noqa: E402
from verity import ripper as rp  # noqa: E402
from verity.config import Config  # noqa: E402

LENGTHS = [300, 450, 200]          # sectors
PREGAP_2 = 30                      # track 2 has a 30-sector pre-gap (INDEX 00)


def msf(frames):
    return f"{frames // 4500:02d}:{frames // 75 % 60:02d}:{frames % 75:02d}"


def make_image(folder, fmt="flac", htoa=0, encoding="utf-8", short=0, name="Album"):
    rng = np.random.default_rng(7)
    total = htoa + sum(LENGTHS)
    pcm = rng.integers(-12000, 12000, size=total * 588 * 2, dtype=np.int16).astype("<i2")
    if short:
        pcm = pcm[:-short * 2]
    wav = os.path.join(folder, f"{name}.wav")
    with wave.open(wav, "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(44100)
        w.writeframes(pcm.tobytes())
    audio = wav
    if fmt == "flac":
        subprocess.run(["flac", "--silent", "-f", "-o", os.path.join(folder, f"{name}.flac"), wav],
                       check=True)
        os.remove(wav)
        audio = os.path.join(folder, f"{name}.flac")
    starts, pos = [], htoa
    for n in LENGTHS:
        starts.append(pos)
        pos += n
    lines = ['REM GENRE "Jazz"', "REM DATE 1999", 'PERFORMER "Café Trio"',
             'TITLE "Live at the Blue Room"', "CATALOG 0724384960650",
             f'FILE "{name}.wav" WAVE']        # EAC writes .wav even after encoding to FLAC
    for i, s in enumerate(starts, 1):
        lines += [f"  TRACK {i:02d} AUDIO", f'    TITLE "Song {i}"', '    PERFORMER "Café Trio"',
                  f"    ISRC USABC990000{i}"]
        if i == 1 and htoa:
            lines.append("    INDEX 00 00:00:00")
        if i == 2:
            lines.append(f"    INDEX 00 {msf(s - PREGAP_2)}")
        lines.append(f"    INDEX 01 {msf(s)}")
    cue = os.path.join(folder, f"{name}.cue")
    with open(cue, "w", encoding=encoding, newline="\r\n") as fh:
        fh.write("\n".join(lines) + "\n")
    return cue, audio, pcm, starts


def slice_pcm(pcm, start, length):
    return pcm[start * 588 * 2:(start + length) * 588 * 2].tobytes()


needs_flac = pytest.mark.skipif(not shutil.which("flac"), reason="flac not installed")


def test_parse_cue_cp1252_and_quotes(tmp_path):
    cue, *_ = make_image(str(tmp_path), fmt="wav", encoding="cp1252")
    c = cs.parse_cue(cue)
    assert c.performer == "Café Trio" and c.title == "Live at the Blue Room"
    assert c.genre == "Jazz" and c.date == "1999" and c.files == ["Album.wav"]
    assert [t.number for t in c.tracks] == [1, 2, 3]
    assert c.tracks[1].indexes == {0: 300 - PREGAP_2, 1: 300}
    assert c.tracks[2].isrc == "USABC9900003"


def test_cue_to_toc(tmp_path):
    cue, *_ = make_image(str(tmp_path), fmt="wav", htoa=40)
    toc = cs.cue_to_toc(cs.parse_cue(cue), 40 + sum(LENGTHS))
    assert [(t.start, t.length) for t in toc.tracks] == [(40, 300), (340, 450), (790, 200)]
    assert toc.has_htoa and toc.htoa_length == 40
    assert toc.tracks[1].pregap == PREGAP_2 and toc.gaps_detected
    assert toc.mcn == "0724384960650"
    with pytest.raises(cs.CueError):
        cs.cue_to_toc(cs.parse_cue(cue), 500)          # image too short


@needs_flac
@pytest.mark.parametrize("fmt", ["flac", "wav"])
def test_split_matches_source_and_accuraterip(tmp_path, monkeypatch, fmt):
    src = tmp_path / "src"
    src.mkdir()
    (src / "folder.jpg").write_bytes(b"\xff\xd8\xff\xe0jpeg")
    cue, image, pcm, starts = make_image(str(src), fmt=fmt)
    img = cs.open_image(cue)
    assert img.image == image                          # found despite FILE saying .wav
    toc = img.toc
    true_crcs = [ar.checksums(slice_pcm(pcm, t.start, t.length), i == 0, i == 2)[1]
                 for i, t in enumerate(toc.audio_tracks)]
    raw = build_ar_response(toc, true_crcs)
    monkeypatch.setattr(ar, "fetch", lambda t: ar.parse_response(raw, 3))
    cfg = Config(output_dir=str(tmp_path / "out"), output_format="flac")
    try:
        res = rp.Ripper(cs.split_config(cfg), toc, img.album, img.drive, 0,
                        reader=img.reader).run()
    finally:
        img.close()
    assert res.all_ok, [(t.status, t.message) for t in res.tracks]
    assert all(t.ar.status == "accurate" and t.file_verified for t in res.tracks)
    assert all(len(t.crcs) == 1 for t in res.tracks)  # no pointless second read
    assert res.album_dir.replace(os.sep, "/").endswith("Café Trio/1999 - Live at the Blue Room")
    dec = subprocess.run(["flac", "-d", "-c", "--silent", "--force-raw-format", "--endian=little",
                          "--sign=signed", os.path.join(res.album_dir, "02 - Song 2.flac")],
                         capture_output=True).stdout
    assert dec == slice_pcm(pcm, starts[1], LENGTHS[1])
    from mutagen.flac import FLAC
    f = FLAC(os.path.join(res.album_dir, "01 - Song 1.flac"))
    assert f["ARTIST"] == ["Café Trio"] and f["ISRC"] == ["USABC9900001"]
    assert f["GENRE"] == ["Jazz"] and len(f.pictures) == 1
    log = open(res.log_path, encoding="utf-8").read()
    assert "Source image:" in log and "Read offset correction" not in log
    assert "3 of 3 tracks accurately ripped" in log
    if fmt == "flac":
        assert "integrity test (MD5) passed" in log
    new_cue = open([os.path.join(res.album_dir, n) for n in os.listdir(res.album_dir)
                    if n.endswith(".cue")][0], encoding="utf-8").read()
    assert "INDEX 00" in new_cue                        # the pre-gap survives
    assert not os.path.exists(img.reader._tmp)          # decoded copy cleaned up


@needs_flac
def test_split_htoa_and_short_image(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "fetch", lambda t: None)
    cue, _image, pcm, starts = make_image(str(tmp_path), fmt="wav", htoa=40, short=100)
    img = cs.open_image(cue)
    assert "short of a whole CD sector" in img.toc.extra["toc_note"]
    try:
        res = rp.Ripper(cs.split_config(Config(output_dir=str(tmp_path / "out"))), img.toc,
                        img.album, img.drive, 0, reader=img.reader).run()
    finally:
        img.close()
    names = sorted(os.listdir(res.album_dir))
    assert any(n.startswith("00 - Hidden Track One Audio") for n in names)
    last = subprocess.run(["flac", "-d", "-c", "--silent", "--force-raw-format", "--endian=little",
                           "--sign=signed", os.path.join(res.album_dir, "03 - Song 3.flac")],
                          capture_output=True).stdout
    assert last[:-400] == slice_pcm(pcm, starts[2], LENGTHS[2])   # pcm is 100 samples short
    assert last[-400:] == b"\x00" * 400                 # padded to a whole sector


def test_multi_file_cue_refused(tmp_path):
    p = tmp_path / "a.cue"
    p.write_text('FILE "01.flac" WAVE\n TRACK 01 AUDIO\n  INDEX 01 00:00:00\n'
                 'FILE "02.flac" WAVE\n TRACK 02 AUDIO\n  INDEX 01 00:00:00\n')
    with pytest.raises(cs.CueError, match="already split"):
        cs.open_image(str(p))


def test_non_cd_audio_refused(tmp_path):
    with wave.open(str(tmp_path / "hi.wav"), "wb") as w:
        w.setnchannels(2); w.setsampwidth(3); w.setframerate(96000)
        w.writeframes(b"\x00" * 6 * 1000)
    (tmp_path / "hi.cue").write_text('FILE "hi.wav" WAVE\n TRACK 01 AUDIO\n  INDEX 01 00:00:00\n')
    with pytest.raises(cs.CueError, match="Only CD audio"):
        cs.open_image(str(tmp_path / "hi.cue"))
