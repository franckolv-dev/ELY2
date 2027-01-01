"""Montage vidéo : de vraies petites vidéos, montées par le vrai ffmpeg."""
from __future__ import annotations

import asyncio
import base64
import io
import shutil
import subprocess

import pytest

from ely.tools import TOOLS, ToolContext, execute, video

pytestmark = pytest.mark.skipif(not video.ready(), reason="ffmpeg absent")


async def _noop(*a):
    pass


def ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def pixel(path, t: float, x: int, y: int) -> tuple:
    return tuple(subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(path), "-frames:v", "1", "-vf", f"crop=2:2:{x}:{y}",
                                 "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout[:3])


@pytest.fixture
def ctx(user):
    c = ToolContext(user={**user, "role": "user"}, conversation_id=0, run_id=0, emit=_noop)
    c.workspace.mkdir(parents=True, exist_ok=True)
    return c


@pytest.fixture
def beach(ctx):
    path = ctx.workspace / "plage.mp4"
    ff("-f", "lavfi", "-i", "color=blue:s=360x640:r=30:d=4", "-f", "lavfi", "-i", "sine=440:d=4", "-pix_fmt", "yuv420p",
       "-metadata", "location=+48.85+002.35/", "-movflags", "use_metadata_tags", str(path))
    return path


async def test_an_ordinary_account_adds_a_text_at_a_given_moment(ctx, beach):
    before = beach.read_bytes()
    args = {"clips": [{"path": "plage.mp4", "end": -1}], "name": "été",
            "texts": [{"text": "Plage", "start": 1, "end": 2, "position": "top", "style": "box", "color": "red", "animation": "none"}]}
    r = await execute(ctx, "video_edit", args)
    assert not r.is_error and r.files == ["Vidéos/été.mp4"], r.content
    made = ctx.workspace / r.files[0]
    info = video.probe(made)
    assert abs(info["duration"] - 3) < 0.1 and (info["w"], info["h"]) == (360, 640) and info["audio"]
    column = range(70, 130, 4)  # bande du haut : le fond rouge du texte n'y est que de 1 à 2 s
    assert [any(pixel(made, t, 180, y)[0] > 150 for y in column) for t in (0.5, 1.5, 2.5)] == [False, True, False]
    assert r.images and base64.b64decode(r.images[0]["data"])[:2] == b"\xff\xd8"
    assert b"48.85" in before and b"48.85" not in made.read_bytes()
    again = await execute(ctx, "video_edit", args)
    assert again.files == ["Vidéos/été-2.mp4"] and beach.read_bytes() == before


async def test_clips_photo_music_and_transitions_make_one_vertical_video(ctx, beach):
    from PIL import Image

    ws = ctx.workspace
    ff("-f", "lavfi", "-i", "color=green:s=640x360:r=25:d=2", "-pix_fmt", "yuv420p", str(ws / "muette.mp4"))
    ff("-display_rotation", "90", "-i", str(ws / "muette.mp4"), "-c", "copy", str(ws / "tournee.mp4"))
    ff("-f", "lavfi", "-i", "sine=220:d=1", str(ws / "air.wav"))
    Image.new("RGB", (300, 200), "white").save(ws / "photo.jpg")
    turned = video.probe(ws / "tournee.mp4")
    assert (turned["w"], turned["h"]) == (360, 640)
    r = await execute(ctx, "video_edit", {
        "clips": ["plage.mp4", {"path": "muette.mp4", "speed": 0.5}, {"path": "tournee.mp4"}, {"path": "photo.jpg", "end": 1.5}],
        "format": "9:16", "transition": "fade", "look": "vivid", "fade": True, "zoom": True, "music": "air.wav"})
    assert not r.is_error, r.content
    info = video.probe(ws / r.files[0])
    assert (info["w"], info["h"]) == (1080, 1920) and info["audio"]
    assert abs(info["duration"] - (4 + 4 + 2 + 1.5 - 3 * 0.5)) < 0.15


def test_every_look_and_transition_is_known_to_ffmpeg(tmp_path):
    for look in video.LOOKS.values():
        ff("-f", "lavfi", "-i", "color=blue:s=64x64:d=0.1", "-vf", look, "-f", "null", "-")
    for t in video.TRANSITIONS.values():
        ff("-f", "lavfi", "-i", "color=blue:s=64x64:d=1", "-f", "lavfi", "-i", "color=red:s=64x64:d=1", "-filter_complex",
           f"[0][1]xfade=transition={t}:duration=0.5:offset=0.5", "-f", "null", "-")


@pytest.mark.parametrize("trap", ["#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\n{other}\n#EXT-X-ENDLIST\n", "ffconcat version 1.0\nfile '{other}'\n"])
async def test_a_playlist_disguised_as_a_video_opens_no_other_file(ctx, tmp_path, trap):
    secret = tmp_path / "secret.mp4"
    ff("-f", "lavfi", "-i", "color=red:s=64x64:d=4", "-pix_fmt", "yuv420p", str(secret))
    (ctx.workspace / "piege.mp4").write_text(trap.format(other=secret))
    r = await execute(ctx, "video_edit", {"clips": ["piege.mp4"]})
    assert r.is_error and not r.files
    assert not (await execute(ctx, "file_read", {"path": "piege.mp4"})).images
    assert (await execute(ctx, "video_edit", {"clips": [str(secret)]})).is_error


async def test_a_received_video_is_seen_by_the_model(ctx, beach):
    from PIL import Image

    r = await execute(ctx, "file_read", {"path": "plage.mp4"})
    assert "4.0 s, 360×640, avec son" in r.content
    board = Image.open(io.BytesIO(base64.b64decode(r.images[0]["data"])))
    assert board.width > board.height and board.getpixel((120, 200))[2] > 150


async def test_impossible_requests_are_explained(ctx, beach):
    for args, why in (({"clips": [{"path": "plage.mp4", "start": 9}]}, "dure 4.0 s"),
                      ({"clips": ["plage.mp4"], "texts": [{"text": "Fin", "start": 30}]}, "n'apparaît jamais"),
                      ({"clips": ["plage.mp4"], "texts": [{"text": "Fin", "color": "zut"}]}, "couleur inconnue"),
                      ({"clips": ["absente.mp4"]}, "introuvable")):
        r = await execute(ctx, "video_edit", args)
        assert r.is_error and why in r.content


async def test_stopping_the_task_stops_the_encoding(ctx, beach, monkeypatch):
    started = []
    real = asyncio.create_subprocess_exec

    async def spy(*a, **kw):
        started.append(await real(*a, **kw))
        return started[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    monkeypatch.setitem(video.LOOKS, "vivid", "realtime")  # dure autant que la vidéo
    task = asyncio.create_task(execute(ctx, "video_edit", {"clips": [{"path": "plage.mp4", "speed": 0.25}], "look": "vivid"}))
    while not started:
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert started[0].returncode == -9 and not (ctx.workspace / "Vidéos").exists()


def test_the_tool_disappears_without_ffmpeg(ctx, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert TOOLS["video_edit"].available(ctx) is False
