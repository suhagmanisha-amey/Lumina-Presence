"""Turning a draft into a short vertical text reel.

A reel here is a sequence of short on-screen lines ("beats") shown one after
another over a plain branded background, rendered locally with Pillow and
encoded with ffmpeg. No footage, no stock media, no generated faces: the words
are the content, which suits a coaching account where the point is the idea.

Two steps, kept apart so each can be tested and rerun on its own:

    write_reel_script(config, draft)  -> list[str]   (one Claude call)
    render_reel(beats, path, style)   -> Path        (local, no network)

The rendered file goes into assets/library/ so the existing publisher posts it
as a Reel (it already treats .mp4 as REELS) from the same MEDIA_BASE_URL.

The audio track is silent. Instagram's API cannot attach licensed music; add a
sound in the app after publishing if you want one.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from .config import ASSET_DIR, Config
from .models import Draft

WIDTH, HEIGHT = 1080, 1920
FPS = 30
FADE_SECONDS = 0.4
MARGIN_X = 110
MAX_FONT, MIN_FONT = 92, 54

REEL_PREFIX = "reel-"


class ReelError(RuntimeError):
    """Raised when a reel cannot be written or rendered. Message is user-facing."""


# --------------------------------------------------------------------------
# style


@dataclass(frozen=True)
class ReelStyle:
    background: str = "#121212"
    text: str = "#F4F1EA"
    accent: str = "#B8B2A7"
    font: str = ""
    handle: str = ""

    @classmethod
    def from_config(cls, config: Config) -> "ReelStyle":
        return cls(
            background=str(config.get("reels.background", cls.background) or cls.background),
            text=str(config.get("reels.text", cls.text) or cls.text),
            accent=str(config.get("reels.accent", cls.accent) or cls.accent),
            font=str(config.get("reels.font", "") or ""),
            handle=str(config.get("reels.handle", "") or ""),
        )


# --------------------------------------------------------------------------
# script


class _Script(BaseModel):
    beats: list[str] = Field(
        description=(
            "3 to 6 on-screen lines, shown one at a time. The first stops the "
            "scroll; the last lands the point. Each under 14 words."
        )
    )


_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0000FE0F\U0000200D]", re.UNICODE
)


def clean_beat(text: str) -> str:
    """Make a line safe and on-brand for the screen.

    Dashes used as punctuation become commas (the brand avoids them), emoji are
    dropped (the fonts can't draw them), and hashtags never belong on screen.
    """
    text = _EMOJI.sub("", text)
    text = re.sub(r"\s*[—–]\s*", ", ", text)  # em / en dash
    text = re.sub(r"\s+-{1,2}\s+", ", ", text)  # spaced hyphen used as a dash
    text = re.sub(r"#\w+", "", text)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    text = re.sub(r",\s*,", ",", text)
    return text.strip(" ,")


def _script_prompt(config: Config, draft: Draft) -> str:
    from .compose import _voice_block

    topic = ""
    if draft.topic:
        topic = (
            f"\n\nTopic: {draft.topic.title}\nAngle: {draft.topic.angle}"
        )
    return "\n\n".join(
        [
            f"Turn this Instagram caption for {config.brand_name} into the "
            "on-screen text of a short vertical reel. Plain background, one line "
            "on screen at a time, no voiceover, so the lines must carry the idea "
            "by themselves.",
            _voice_block(config),
            f"<caption>\n{draft.caption}\n</caption>{topic}",
            "Requirements:\n"
            "- 3 to 6 lines. Each under 14 words; shorter reads better on a phone.\n"
            "- Line 1 is a specific, concrete statement that stops the scroll. "
            "Not a question.\n"
            "- The last line lands the point. No call to action, no 'follow for more'.\n"
            "- Never use dashes of any kind as punctuation. Use commas or full stops.\n"
            "- No hashtags, no emoji.\n"
            "- Every claim must already be in the caption. Add nothing new.",
        ]
    )


def write_reel_script(config: Config, draft: Draft) -> list[str]:
    """Ask the model for the on-screen lines. Returns cleaned, non-empty beats."""
    if not config.credentials.anthropic_api_key:
        raise ReelError("ANTHROPIC_API_KEY is not set, so no reel script can be written.")

    import anthropic

    from .compose import MODEL

    client = anthropic.Anthropic(api_key=config.credentials.anthropic_api_key)
    response = client.messages.parse(
        model=MODEL,
        max_tokens=4000,
        thinking={"type": "adaptive"},
        output_config={"effort": "medium"},
        messages=[{"role": "user", "content": _script_prompt(config, draft)}],
        output_format=_Script,
    )
    script = response.parsed_output
    if script is None:
        raise ReelError(
            f"The reel writer returned nothing usable (stop_reason={response.stop_reason})."
        )

    beats = [b for b in (clean_beat(x) for x in script.beats) if b]
    if len(beats) < 2:
        raise ReelError("The reel writer returned fewer than two usable lines.")
    return beats[:6]


# --------------------------------------------------------------------------
# rendering


def ffmpeg_path() -> str | None:
    return shutil.which("ffmpeg")


def _hex(colour: str) -> tuple[int, int, int]:
    value = colour.strip().lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    if not re.fullmatch(r"[0-9a-fA-F]{6}", value):
        raise ReelError(f"'{colour}' is not a hex colour like #121212.")
    return tuple(int(value[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _font(style: ReelStyle, size: int):
    from PIL import ImageFont

    candidates = [style.font] if style.font else []
    candidates += ["DejaVuSerif-Bold.ttf", "LiberationSerif-Bold.ttf", "DejaVuSans-Bold.ttf"]
    for name in candidates:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    if style.font:
        raise ReelError(f"Could not load the reel font at {style.font}.")
    return ImageFont.load_default(size=size)


def _wrap(draw, text: str, font, max_width: int) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in text.split():
        trial = f"{current} {word}".strip()
        if draw.textlength(trial, font=font) <= max_width or not current:
            current = trial
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def _beat_seconds(text: str) -> float:
    """Long enough to read twice at a comfortable pace."""
    return min(6.0, max(2.4, 1.2 + 0.36 * len(text.split())))


def _text_layer(text: str, style: ReelStyle, bold_first: bool):
    """Render one beat as an RGBA layer, auto-sizing the font to fit."""
    from PIL import Image, ImageDraw

    layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    max_width = WIDTH - 2 * MARGIN_X
    top_size = MAX_FONT + (8 if bold_first else 0)

    size = top_size
    while True:
        font = _font(style, size)
        lines = _wrap(draw, text, font, max_width)
        too_wide = any(draw.textlength(line, font=font) > max_width for line in lines)
        line_height = int(size * 1.28)
        if (not too_wide and len(lines) * line_height < HEIGHT * 0.55) or size <= MIN_FONT:
            break
        size -= 4

    block = len(lines) * line_height
    y = (HEIGHT - block) // 2 - 40
    colour = _hex(style.text) + (255,)
    for line in lines:
        draw.text((MARGIN_X, y), line, font=font, fill=colour)
        y += line_height
    return layer


def _chrome(style: ReelStyle, brand: str):
    """Static parts of every frame: background, accent rule, footer."""
    from PIL import Image, ImageDraw

    frame = Image.new("RGB", (WIDTH, HEIGHT), _hex(style.background))
    draw = ImageDraw.Draw(frame)
    accent = _hex(style.accent)
    draw.rectangle((MARGIN_X, 300, MARGIN_X + 90, 306), fill=accent)

    footer = style.handle or brand
    if footer:
        font = _font(style, 34)
        draw.text((MARGIN_X, HEIGHT - 260), footer, font=font, fill=accent)
    return frame


def render_reel(
    beats: list[str],
    output: Path,
    style: ReelStyle | None = None,
    *,
    brand: str = "",
) -> Path:
    """Encode the beats to an H.264 MP4 Instagram accepts as a Reel."""
    from PIL import Image, ImageDraw

    if not beats:
        raise ReelError("A reel needs at least one line of text.")
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        raise ReelError("ffmpeg is not installed, so reels cannot be rendered.")

    style = style or ReelStyle()
    base = _chrome(style, brand)
    layers = [_text_layer(b, style, i == 0) for i, b in enumerate(beats)]
    durations = [_beat_seconds(b) for b in beats]
    total_frames = sum(round(d * FPS) for d in durations)
    accent = _hex(style.accent)

    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_suffix(".part.mp4")
    command = [
        ffmpeg, "-y", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{WIDTH}x{HEIGHT}",
        "-r", str(FPS), "-i", "-",
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
        "-shortest",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        "-c:a", "aac", "-b:a", "64k",
        str(tmp),
    ]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert process.stdin is not None

    fade = int(FADE_SECONDS * FPS)
    done = 0
    try:
        for layer, seconds in zip(layers, durations):
            frames = round(seconds * FPS)
            shown = base.copy()
            shown.paste(layer, (0, 0), layer)
            # Fade in and out; each opacity step is blended once and reused.
            cache = {fade: shown}
            for i in range(frames):
                key = max(0, min(fade, i + 1, frames - i))
                if key not in cache:
                    cache[key] = Image.blend(base, shown, key / fade)
                frame = cache[key].copy()
                # progress rule along the bottom
                done += 1
                bar = int((WIDTH - 2 * MARGIN_X) * done / total_frames)
                ImageDraw.Draw(frame).rectangle(
                    (MARGIN_X, HEIGHT - 180, MARGIN_X + bar, HEIGHT - 176), fill=accent
                )
                process.stdin.write(frame.tobytes())
        process.stdin.close()
    except BrokenPipeError:
        pass
    stderr = process.stderr.read().decode(errors="replace") if process.stderr else ""
    if process.wait() != 0:
        tmp.unlink(missing_ok=True)
        raise ReelError(f"ffmpeg failed: {stderr.strip()[-400:]}")

    tmp.replace(output)
    return output


def reel_path(draft_id: str, directory: Path | None = None) -> Path:
    return (directory or ASSET_DIR) / f"{REEL_PREFIX}{draft_id}.mp4"


def attach_reel(config: Config, draft: Draft, *, directory: Path | None = None) -> Path:
    """Write the script, render the reel, and point the draft at it."""
    from .sources.assets import _asset_id

    beats = write_reel_script(config, draft)
    path = render_reel(
        beats,
        reel_path(draft.id, directory),
        ReelStyle.from_config(config),
        brand=config.brand_name,
    )
    draft.reel_script = beats
    draft.asset_filename = path.name
    draft.asset_id = _asset_id(path)
    return path
