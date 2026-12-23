"""The "ffmpeg" symlink in the temp dir must follow imageio-ffmpeg's binary.

The link outlives the venv it points into: after a venv was rebuilt, the old
code saw a broken link as missing, tried to create it again and crashed on
import.
"""
import os
import pathlib
import subprocess
import sys

import main

BACKEND = pathlib.Path(__file__).resolve().parents[1]


def binary(tmp_path, name):
    path = tmp_path / name
    path.write_text("not really ffmpeg")
    return str(path)


def test_creates_the_link(tmp_path):
    real = binary(tmp_path, "ffmpeg-v7")
    main._link_ffmpeg(real, tmp_path / "bin")
    assert os.readlink(tmp_path / "bin" / "ffmpeg") == real


def test_replaces_a_broken_link(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "ffmpeg").symlink_to(tmp_path / "deleted-venv" / "ffmpeg-v7")
    real = binary(tmp_path, "ffmpeg-v7")
    main._link_ffmpeg(real, bin_dir)
    assert os.readlink(bin_dir / "ffmpeg") == real


def test_repoints_a_link_to_another_binary_and_leaves_no_temp_file(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "ffmpeg").symlink_to(binary(tmp_path, "ffmpeg-v6"))
    real = binary(tmp_path, "ffmpeg-v7")
    main._link_ffmpeg(real, bin_dir)
    assert os.readlink(bin_dir / "ffmpeg") == real
    assert [p.name for p in bin_dir.iterdir()] == ["ffmpeg"]


def test_leaves_a_correct_link_alone(tmp_path):
    real = binary(tmp_path, "ffmpeg-v7")
    main._link_ffmpeg(real, tmp_path / "bin")
    before = os.lstat(tmp_path / "bin" / "ffmpeg").st_ino
    main._link_ffmpeg(real, tmp_path / "bin")
    assert os.lstat(tmp_path / "bin" / "ffmpeg").st_ino == before


def test_survives_a_temp_link_left_by_a_crash(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / f"ffmpeg.{os.getpid()}.tmp").symlink_to(tmp_path / "gone")
    real = binary(tmp_path, "ffmpeg-v7")
    main._link_ffmpeg(real, bin_dir)
    assert os.readlink(bin_dir / "ffmpeg") == real
    assert [p.name for p in bin_dir.iterdir()] == ["ffmpeg"]


def test_importing_main_heals_a_link_into_a_deleted_venv(tmp_path):
    # The state a rebuilt venv leaves behind; importing main used to crash on it.
    bin_dir = tmp_path / "videonotes_ffmpeg_bin"
    bin_dir.mkdir()
    (bin_dir / "ffmpeg").symlink_to(tmp_path / "old-venv" / "ffmpeg")
    env = {**os.environ, "TMPDIR": str(tmp_path), "DATA_DIR": str(tmp_path / "data")}
    check = ("import os, main; "
             "print(os.readlink(main._ffmpeg_bin_dir / 'ffmpeg') == main._ffmpeg_real, "
             "str(main._ffmpeg_bin_dir) in os.environ['PATH'].split(os.pathsep))")
    r = subprocess.run([sys.executable, "-c", check], cwd=BACKEND, env=env,
                       capture_output=True, text=True, timeout=120)
    # Only the exception line: a full traceback could show settings values.
    assert r.returncode == 0, r.stderr.strip().splitlines()[-1:]
    assert r.stdout.split()[-2:] == ["True", "True"]
