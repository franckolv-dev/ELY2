"""Montage de vidéos courtes avec ffmpeg : extraits, textes, effets, musique.

L'outil est ouvert à tous les comptes : il n'exécute aucun code, ne reçoit que des réglages (nombres bornés, choix dans une
liste) et ne lit que l'espace de fichiers de la personne. Les vidéos viennent de tiers : formats et protocoles de ffmpeg
sont limités, sinon un faux « .mp4 » (liste de lecture) ferait lire un autre fichier du Mac ou appeler une adresse.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

from . import ToolContext, ToolResult, tool
from .files import IMAGE_EXT, child_env, jpeg_for_model

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".3gp", ".mpg", ".mpeg"}
SAFE_INPUT = ["-protocol_whitelist", "file", "-format_whitelist",
              "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,mp3,wav,aac,flac,ogg"]
FPS = 30
MAX_SECONDS = 600
TIMEOUT = 840  # inférieur au délai de l'outil : un montage trop long est un échec net, pas un résultat incertain
FORMATS = {"9:16": (1080, 1920), "1:1": (1080, 1080), "4:5": (1080, 1350), "16:9": (1920, 1080)}
TRANSITIONS = {"fade": "fade", "slide": "slideleft", "zoom": "zoomin", "circle": "circleopen", "flash": "fadewhite"}
LOOKS = {
    "vivid": "eq=contrast=1.06:saturation=1.35",
    "bright": "eq=brightness=0.05:gamma=1.12:saturation=1.08",
    "warm": "colortemperature=temperature=5200,eq=saturation=1.1",
    "cold": "colortemperature=temperature=8200",
    "bw": "hue=s=0,eq=contrast=1.1",
    "vintage": "curves=preset=vintage,vignette=PI/5",
    "cinema": "eq=contrast=1.12:saturation=0.9,vignette=PI/5",
}
FONTS = [("/System/Library/Fonts/Avenir Next.ttc", "Bold"), ("/System/Library/Fonts/Helvetica.ttc", "Bold")]
EMOJI_FONTS = [("/System/Library/Fonts/Apple Color Emoji.ttc", 160), ("/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf", 109)]
_PICTO = "[\U0001F300-\U0001FAFF\u2300-\u23FF\u2600-\u27BF\u2B00-\u2BFF]\uFE0F?[\U0001F3FB-\U0001F3FF]?"
EMOJI = re.compile(f"([\U0001F1E6-\U0001F1FF]{{2}}|[0-9#*]\uFE0F?\u20E3|{_PICTO}(?:\u200D{_PICTO})*)")
_one_at_a_time = asyncio.Semaphore(1)  # un montage occupe tous les cœurs du Mac


class BadRequest(Exception):
    """Demande impossible : le message est rendu tel quel au modèle."""


def ready() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _num(value, default: float, low: float, high: float) -> float:
    if value in (None, ""):
        return default
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise BadRequest(f"nombre attendu, reçu : {value!r}") from None
    if n != n:
        raise BadRequest("nombre attendu")
    return min(max(n, low), high)


def _clock(s: float) -> str:
    return f"{int(s // 60)}:{s % 60:04.1f}"


def probe(path: Path) -> dict:
    """Durée, dimensions affichées (rotation du téléphone comprise), son, HDR."""
    r = subprocess.run(["ffprobe", "-v", "error", *SAFE_INPUT, "-show_format", "-show_streams", "-of", "json", str(path)],
                       capture_output=True, timeout=30, env=child_env(path.parent))
    if r.returncode:
        raise BadRequest(f"{path.name} n'est pas une vidéo ou un son lisible")
    d = json.loads(r.stdout)
    streams = d.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    out = {"duration": float(d.get("format", {}).get("duration") or 0), "video": bool(v),
           "audio": any(s.get("codec_type") == "audio" for s in streams), "w": 0, "h": 0, "hdr": False}
    if v:
        out["w"], out["h"] = v["width"], v["height"]
        turn = next((s["rotation"] for s in v.get("side_data_list", []) if "rotation" in s), 0)
        if abs(int(turn)) % 180 == 90:
            out["w"], out["h"] = out["h"], out["w"]
        out["hdr"] = v.get("color_transfer") in ("arib-std-b67", "smpte2084")
    return out


def sheet(path: Path, info: dict, times: list[float] | None = None) -> dict:
    """Planche d'images horodatées : ce que le modèle voit de la vidéo."""
    from PIL import Image, ImageDraw

    times = times or [info["duration"] * (i + 0.5) / 12 for i in range(12)]
    frames = []
    for t in times:
        r = subprocess.run(["ffmpeg", "-v", "error", *SAFE_INPUT, "-ss", f"{t:.3f}", "-i", str(path), "-frames:v", "1",
                            "-vf", "scale=400:400:force_original_aspect_ratio=decrease", "-f", "image2pipe", "-c:v", "png", "-"],
                           capture_output=True, timeout=30, env=child_env(path.parent))
        if r.stdout:
            img = Image.open(io.BytesIO(r.stdout)).convert("RGB")
            d = ImageDraw.Draw(img)
            d.rectangle((0, 0, 74, 26), fill="black")
            d.text((5, 2), _clock(t), font=_font(18), fill="white")
            frames.append(img)
    if not frames:
        raise BadRequest(f"aucune image lisible dans {path.name}")
    w, h = frames[0].size
    cols = 6 if h > w else 4
    board = Image.new("RGB", (cols * (w + 4), -(-len(frames) // cols) * (h + 4)), "gray")
    for i, f in enumerate(frames):
        board.paste(f, (i % cols * (w + 4), i // cols * (h + 4)))
    buf = io.BytesIO()
    board.save(buf, "PNG")
    return {"media_type": "image/jpeg", "data": jpeg_for_model(buf.getvalue())[0]}


def overview(path: Path) -> tuple[str, list[dict]]:
    """Description d'une vidéo pour file_read."""
    try:
        info = probe(path)
        if not info["video"] or not info["duration"]:
            return f"{path.name} : pas de vidéo lisible dans ce fichier.", []
        return (f"Vidéo {path.name} : {info['duration']:.1f} s, {info['w']}×{info['h']}, {'avec' if info['audio'] else 'sans'} son. "
                "Planche d'images avec leur instant (minutes:secondes) ; le son n'est pas écouté. Montage : video_edit."), [sheet(path, info)]
    except (BadRequest, subprocess.TimeoutExpired) as e:
        return f"Vidéo illisible : {e}", []


@lru_cache(maxsize=64)
def _font(px: int):
    from PIL import ImageFont

    for path, style in FONTS:
        if Path(path).exists():
            for i in range(12):
                try:
                    f = ImageFont.truetype(path, px, index=i)
                except OSError:
                    break
                if f.getname()[1] == style:
                    return f
    import matplotlib

    return ImageFont.truetype(str(Path(matplotlib.get_data_path()) / "fonts/ttf/DejaVuSans-Bold.ttf"), px)


@lru_cache(maxsize=128)
def _emoji(cluster: str, px: int):
    """Émoji en couleur à la taille du texte ; None sans police d'émojis sur la machine."""
    from PIL import Image, ImageDraw, ImageFont

    for path, size in EMOJI_FONTS:
        if Path(path).exists():
            img = Image.new("RGBA", (size * 2, size * 2))
            ImageDraw.Draw(img).text((size // 4, size // 4), cluster, font=ImageFont.truetype(path, size), embedded_color=True)
            box = img.getbbox()
            if box:
                img = img.crop(box)
                return img.resize((max(1, round(img.width * px / img.height)), px), Image.LANCZOS)
    return None


def _runs(line: str, px: int) -> list[tuple]:
    """Ligne découpée en morceaux (texte ou image d'émoji, largeur)."""
    out = []
    for i, part in enumerate(EMOJI.split(line)):
        if not part:
            continue
        img = _emoji(part, px) if i % 2 else None
        out.append((img, img.width + px // 10) if img else (part, _font(px).getlength(part)))
    return out


def text_image(text: str, width: int, px: int, style: str, color: str, dest: Path) -> tuple[int, int]:
    """Texte centré, replié à la largeur donnée, sur fond transparent. Rend ses dimensions."""
    from PIL import Image, ImageColor, ImageDraw, ImageFilter

    try:
        rgb = ImageColor.getrgb(color or "white")[:3]
    except ValueError:
        raise BadRequest(f"couleur inconnue : {color} (nom anglais ou #rrggbb)") from None

    def measure(s: str) -> float:
        return sum(w for _, w in _runs(s, px))

    while px > 16 and max((measure(w) for w in text.split()), default=0) > width:
        px = int(px * 0.9)
    lines: list[str] = []
    for paragraph in text.splitlines():
        line = ""
        for word in paragraph.split():
            if line and measure(f"{line} {word}") > width:
                lines.append(line)
                line = word
            else:
                line = f"{line} {word}".strip()
        lines.append(line)
    pad, step = px // 2, int(px * (1.5 if style == "box" else 1.25))
    img = Image.new("RGBA", (int(max(measure(x) for x in lines)) + 4 * pad, step * len(lines) + 2 * pad))
    ink = rgb
    if style == "box":  # la couleur est celle du fond, le texte contraste
        ink = (0, 0, 0) if 0.3 * rgb[0] + 0.59 * rgb[1] + 0.11 * rgb[2] > 140 else (255, 255, 255)
    under = Image.new("RGBA", img.size)
    u, d = ImageDraw.Draw(under), ImageDraw.Draw(img)
    for i, line in enumerate(lines):
        w = measure(line)
        x, base = (img.width - w) / 2, pad + i * step + int(step * 0.5 + px * 0.35)
        if style == "box" and line:
            u.rounded_rectangle((x - pad, pad + i * step, x + w + pad, pad + (i + 1) * step), px // 4, fill=(*rgb, 255))
        for part, w in _runs(line, px):
            if isinstance(part, str):
                if style == "outline":
                    u.text((x, base), part, font=_font(px), fill="black", stroke_width=max(2, px // 11), stroke_fill="black", anchor="ls")
                elif style == "plain":
                    u.text((x, base + px // 20), part, font=_font(px), fill=(0, 0, 0, 170), anchor="ls")
                d.text((x, base), part, font=_font(px), fill=(*ink, 255), anchor="ls")
            else:
                img.alpha_composite(part, (int(x), int(base - px * 0.86)))
            x += w
    if style == "plain":
        under = under.filter(ImageFilter.GaussianBlur(px / 14))
    Image.alpha_composite(under, img).save(dest)
    return img.size


def _source(ctx: ToolContext, path) -> Path:
    p = ctx.resolve_path(str(path or ""))
    if not p.is_file():
        raise BadRequest(f"fichier introuvable : {path}")
    return p


def _atempo(speed: float) -> str:
    out = []
    while speed < 0.5:
        out.append("atempo=0.5")
        speed /= 0.5
    return ",".join([*out, f"atempo={speed:.4f}"])


@lru_cache(maxsize=1)
def _has_scale_vt() -> bool:
    return b" scale_vt " in subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, timeout=30).stdout


def plan(ctx: ToolContext, tmp: Path, clips: list, texts: list, look: str, zoom: bool, transition: str, fade: bool,
         music: str, music_volume, sound_volume, format: str, fit: str) -> tuple[list[str], list[float]]:
    """Commande ffmpeg et instants du résultat à vérifier."""
    from PIL import Image, ImageOps

    if len(clips) > 20 or len(texts) > 30:
        raise BadRequest("20 extraits et 30 textes au plus")
    inputs: list[str] = []
    graph: list[str] = []
    parts = []
    for c in clips:
        c = c if isinstance(c, dict) else {"path": c}
        p = _source(ctx, c.get("path"))
        if p.suffix.lower() in IMAGE_EXT:
            still = tmp / f"photo{len(parts)}.png"
            with Image.open(p) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((2560, 2560))
                im.save(still)
                w, h = im.size
            d = _num(c.get("end"), 3, 0.5, 60)
            parts.append({"d": d, "w": w, "h": h, "audio": False, "hdr": False, "speed": 1,
                          "in": ["-loop", "1", "-framerate", str(FPS), "-t", f"{d:.3f}", "-i", str(still)]})
            continue
        info = probe(p)
        if not info["video"] or not info["duration"]:
            raise BadRequest(f"pas de vidéo dans {p.name}")
        total = info["duration"]
        start, end = _num(c.get("start"), 0, -total, total), _num(c.get("end"), total, -total, total)
        start, end = start + total * (start < 0), end + total * (end < 0)  # négatif : compté depuis la fin
        if end - start < 0.2:
            raise BadRequest(f"extrait vide : {p.name} dure {total:.1f} s, demandé de {start:.1f} à {end:.1f} s")
        speed = _num(c.get("speed"), 1, 0.25, 4)
        parts.append({**info, "d": (end - start) / speed, "speed": speed,
                      "in": [*SAFE_INPUT, "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", str(p)]})

    if format in FORMATS:
        W, H = FORMATS[format]
    else:  # celui du premier extrait, 1920 px au plus
        k = min(1, 1920 / max(parts[0]["w"], parts[0]["h"]))
        W, H = (max(2, round(parts[0][x] * k / 2) * 2) for x in ("w", "h"))

    for i, c in enumerate(parts):
        inputs += c["in"]
        chain = f"[{i}:v:0]"
        if c["hdr"] and _has_scale_vt():  # vidéo HDR d'un téléphone : couleurs délavées sans conversion
            chain += ("format=p010,hwupload,scale_vt=color_matrix=bt709:color_primaries=bt709:color_transfer=bt709,"
                      "hwdownload,format=p010,")
        chain += f"setpts=(PTS-STARTPTS)/{c['speed']:.4f},fps={FPS},"
        cover = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}"
        if fit == "crop" or abs(c["w"] / c["h"] - W / H) < 0.02:
            chain += cover
        else:  # image entière sur un fond flou
            small = f"{W // 16 * 2}:{H // 16 * 2}"
            chain += (f"split[s{i}][f{i}];[s{i}]scale={small}:force_original_aspect_ratio=increase,crop={small},gblur=sigma=6,"
                      f"scale={W}:{H}[b{i}];[f{i}]scale={W}:{H}:force_original_aspect_ratio=decrease[g{i}];[b{i}][g{i}]overlay=(W-w)/2:(H-h)/2")
        chain += f",setsar=1,format=yuv420p,tpad=stop_mode=clone:stop_duration=2,trim=duration={c['d']:.3f},setpts=PTS-STARTPTS"
        if zoom:
            chain += (f",scale={2 * W}:{2 * H},zoompan=z='1+0.12*on/{max(1, c['d'] * FPS):.0f}':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2'"
                      f":d=1:s={W}x{H}:fps={FPS}")
        graph.append(f"{chain},settb=AVTB[v{i}]")
        if c["audio"]:
            graph.append(f"[{i}:a:0]aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,{_atempo(c['speed'])},"
                         f"apad,atrim=duration={c['d']:.3f},asetpts=PTS-STARTPTS[a{i}]")
        else:
            graph.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={c['d']:.3f}[a{i}]")

    total = sum(c["d"] for c in parts)
    if transition in TRANSITIONS and len(parts) > 1:
        t = min(0.5, min(c["d"] for c in parts) / 3)
        at, v, a = parts[0]["d"], "v0", "a0"
        for i in range(1, len(parts)):
            graph.append(f"[{v}][v{i}]xfade=transition={TRANSITIONS[transition]}:duration={t:.3f}:offset={at - t:.3f}[xv{i}]")
            graph.append(f"[{a}][a{i}]acrossfade=d={t:.3f}[xa{i}]")
            at, v, a = at + parts[i]["d"] - t, f"xv{i}", f"xa{i}"
        total = at
    else:
        graph.append("".join(f"[v{i}][a{i}]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=1:a=1[cv][ca]")
        v, a = "cv", "ca"
    if total > MAX_SECONDS:
        raise BadRequest(f"montage de {total:.0f} s : {MAX_SECONDS // 60} minutes au plus")

    if look in LOOKS:
        graph.append(f"[{v}]{LOOKS[look]},format=yuv420p[look]")
        v = "look"
    n, moments = len(parts), []
    for j, t in enumerate(texts):
        t = t if isinstance(t, dict) else {"text": t}
        words = str(t.get("text") or "").strip()
        if not words:
            continue
        start = _num(t.get("start"), 0, 0, total)
        end = _num(t.get("end"), total, 0, total)
        if end - start < 0.2:
            raise BadRequest(f"le texte « {words[:40]} » n'apparaît jamais : de {start:.1f} à {end:.1f} s sur {total:.1f} s")
        px = int(min(W, H) * {"small": 0.05, "large": 0.1}.get(t.get("size"), 0.07))
        png = tmp / f"texte{j}.png"
        style = t.get("style") if t.get("style") in ("plain", "box") else "outline"
        _, h = text_image(words[:500], int(W * 0.8), px, style, str(t.get("color") or "white"), png)
        # marges : en vertical, TikTok et Instagram couvrent le haut et le bas de l'image
        top, bottom = (0.12, 0.78) if H > W else (0.05, 0.95)
        y = {"top": H * top, "center": (H - h) / 2}.get(t.get("position"), H * bottom - h)
        y = max(0, min(y, H - h))
        move, effect = f"{y:.0f}", ""
        if t.get("animation") != "none":
            f = min(0.4, (end - start) / 3)
            effect = f",fade=in:st=0:d={f:.3f}:alpha=1,fade=out:st={end - start - f:.3f}:d={f:.3f}:alpha=1"
            if t.get("animation") == "slide":
                move = f"'{y:.0f}+{px}*pow(1-min((t-{start:.3f})/{f:.3f},1),2)'"
        inputs += ["-loop", "1", "-framerate", str(FPS), "-t", f"{end - start:.3f}", "-i", str(png)]
        graph.append(f"[{n}:v]format=rgba{effect},setpts=PTS+{start:.3f}/TB[t{j}]")
        graph.append(f"[{v}][t{j}]overlay=x=(W-w)/2:y={move}:eof_action=pass:enable='between(t,{start:.3f},{end:.3f})'[o{j}]")
        v, n = f"o{j}", n + 1
        moments.append((start + end) / 2)
    f = min(0.6, total / 4)
    graph.append(f"[{v}]" + (f"fade=in:st=0:d={f:.3f},fade=out:st={total - f:.3f}:d={f:.3f}," if fade else "") + "format=yuv420p[vout]")

    own = _num(sound_volume, 1, 0, 2)
    graph.append(f"[{a}]volume={own:.3f}[own]")
    if music:
        p = _source(ctx, music)
        if not probe(p)["audio"]:
            raise BadRequest(f"pas de son dans {p.name}")
        inputs += [*SAFE_INPUT, "-stream_loop", "-1", "-i", str(p)]
        graph.append(f"[{n}:a:0]aresample=48000,aformat=channel_layouts=stereo,atrim=duration={total:.3f},asetpts=PTS-STARTPTS,"
                     f"volume={_num(music_volume, 0.5, 0, 2):.3f},afade=out:st={max(0, total - 1.5):.3f}:d=1.5[mus]")
        graph.append("[own][mus]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[mix]")
    else:
        graph.append("[own]anull[mix]")
    graph.append(f"[mix]{f'afade=out:st={total - f:.3f}:d={f:.3f}' if fade else 'anull'}[aout]")

    device = ["-init_hw_device", "videotoolbox=vt", "-filter_hw_device", "vt"] if "hwupload" in "".join(graph) else []
    # -map_metadata -1 : la position GPS et l'appareil ne partent pas avec la vidéo publiée
    argv = ["ffmpeg", "-v", "error", "-nostdin", "-y", *device, *inputs, "-filter_complex", ";".join(graph), "-map", "[vout]",
            "-map", "[aout]", "-t", f"{total:.3f}", "-map_metadata", "-1", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(tmp / "montage.mp4")]
    moments = moments[:12]
    k = 12 - len(moments)
    return argv, sorted(moments + [total * (i + 0.5) / k for i in range(k)])


async def _encode(argv: list[str], cwd: Path) -> None:
    proc = await asyncio.create_subprocess_exec("nice", *argv, cwd=str(cwd), env=child_env(cwd), stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.PIPE, start_new_session=True)
    try:
        _, err = await proc.communicate()
    except BaseException:  # délai, tâche annulée ou arrêt d'Ely
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await asyncio.shield(proc.wait())
        raise
    if proc.returncode:
        raise BadRequest(f"ffmpeg a échoué : {err.decode(errors='replace').strip()[-600:]}")


@tool("video_edit", """Monte une vidéo à partir de vidéos ou de photos de l'espace de fichiers : extraits, textes, effets, musique.
Crée un nouveau fichier dans Vidéos/ et te montre une planche du résultat : contrôle-la (texte lisible, sujet non caché).
Regarde d'abord la source avec file_read pour placer les textes. Pour une correction, repars des fichiers d'origine.
Instants en secondes. Ni sons tendance, ni filtres de visage de TikTok : la personne les ajoute dans l'application.
Ensuite, pour publier : social_post avec prepare=true.""",
      {"clips": {"type": "array", "description": "Dans l'ordre. start/end : partie gardée (négatif = depuis la fin) ; photo : end = durée",
                 "items": {"type": "object", "properties": {
                     "path": {"type": "string"}, "start": {"type": "number"}, "end": {"type": "number"},
                     "speed": {"type": "number", "description": "0.25 à 4 ; 0.5 = ralenti"}}, "required": ["path"]}},
       "texts": {"type": "array", "description": "start/end : instants du montage fini (défaut : toute la vidéo). Émojis acceptés",
                 "items": {"type": "object", "properties": {
                     "text": {"type": "string"}, "start": {"type": "number"}, "end": {"type": "number"},
                     "position": {"type": "string", "enum": ["top", "center", "bottom"]},
                     "size": {"type": "string", "enum": ["small", "medium", "large"]},
                     "style": {"type": "string", "enum": ["outline", "plain", "box"], "description": "contour, ombre, ou encadré (color = fond)"},
                     "color": {"type": "string", "description": "Nom anglais ou #rrggbb"},
                     "animation": {"type": "string", "enum": ["fade", "slide", "none"]}}, "required": ["text"]}},
       "look": {"type": "string", "enum": list(LOOKS)},
       "zoom": {"type": "boolean", "description": "Lent zoom avant sur chaque extrait"},
       "transition": {"type": "string", "enum": ["cut", *TRANSITIONS]},
       "fade": {"type": "boolean", "description": "Ouverture et fermeture au noir"},
       "music": {"type": "string", "description": "Fichier son de l'espace de fichiers"},
       "music_volume": {"type": "number", "description": "0 à 2, défaut 0.5"},
       "sound_volume": {"type": "number", "description": "Son d'origine, 0 à 2, défaut 1"},
       "format": {"type": "string", "enum": ["original", *FORMATS], "description": "TikTok, Reels : 9:16"},
       "fit": {"type": "string", "enum": ["blur", "crop"], "description": "Autre format : image entière sur fond flou, ou recadrée"},
       "name": {"type": "string", "description": "Nom du fichier créé"}},
      ["clips"], label="Montage vidéo", icon="🎬", timeout=900, available=lambda ctx: ready(), check=False)
async def video_edit(ctx: ToolContext, clips: list, texts: list | None = None, look: str = "", zoom: bool = False,
                     transition: str = "cut", fade: bool = False, music: str = "", music_volume: float | None = None,
                     sound_volume: float | None = None, format: str = "original", fit: str = "blur", name: str = "") -> ToolResult:
    try:
        async with asyncio.timeout(TIMEOUT), _one_at_a_time:
            with tempfile.TemporaryDirectory(prefix="ely-montage-") as d:
                tmp = Path(d)
                argv, moments = await asyncio.to_thread(plan, ctx, tmp, clips, texts or [], look, zoom, transition, fade, music,
                                                               music_volume, sound_volume, format, fit)
                await _encode(argv, tmp)
                made = tmp / "montage.mp4"
                info = await asyncio.to_thread(probe, made)
                board = await asyncio.to_thread(sheet, made, info, [min(t, info["duration"] - 0.1) for t in moments])
                stem = re.sub(r"[^\w\- ]", "", Path(name).stem).strip()[:80] or "montage"
                dest = ctx.workspace / "Vidéos" / f"{stem}.mp4"
                dest.parent.mkdir(parents=True, exist_ok=True)
                k = 2
                while dest.exists():
                    dest = dest.with_name(f"{stem}-{k}.mp4")
                    k += 1
                shutil.move(made, dest)
    except BadRequest as e:
        return ToolResult(f"Montage impossible : {e}", is_error=True)
    except TimeoutError:
        return ToolResult(f"Montage abandonné après {TIMEOUT // 60} minutes, aucun fichier créé : réduis la durée ou retire le zoom.", is_error=True)
    rel = ctx.rel(dest)
    return ToolResult(f"Montage créé : {rel} ({info['duration']:.1f} s, {info['w']}×{info['h']}, {dest.stat().st_size / 1e6:.1f} Mo). "
                      "Planche du résultat ci-jointe, avec l'instant de chaque image.", files=[rel], images=[board])
