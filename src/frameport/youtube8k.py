"""YouTube VR's optional 8K mode (experimental, off by default): `frameport youtube-8k on|off|status`.

`on` turns on the frame.youtube_8k_list patch (YouTube offers its 144p-4320p list and reports Android 12), updates
YouTube on the Frame and replaces FramePort's video codec with the 8K build in artifacts/hevc-8k-experimental
(native/hevc/build.py --experimental-8k: AV1 above 4K on the Frame's Iris hardware decoder, AV1 up to 4K and VP9 in
software, one decoding thread per core). `off` puts back the normal codec (artifacts/hevc), turns the patch off and
updates YouTube again.

The codec is shared by every game FramePort installs on that Frame. Both builds carry the same revision, and FramePort
keeps a Frame's codec of the same or a newer revision (ensure_video_codec), so the 8K one stays until `off` or a newer
FramePort codec. Changing the codec also moves YouTube's saved codec check (files/media/shared/media.pb) aside: YouTube
keeps what it found at its first check and would otherwise not offer 8K (or 4K) after a codec change.
"""
import base64
import hashlib
import io
import json
import zipfile
from pathlib import Path

from .core.paths import artifacts_dir

YOUTUBE = "com.google.android.apps.youtube.vr.oculus"
PATCHES = ("frame.youtube_8k_list",)
CODEC_LINK = ".local/share/frameport/video-codec/current"
MEDIA_CHECK = f"Applications/quest-frame/{YOUTUBE}/lepton-data/internal/{YOUTUBE}/files/media/shared/media.pb"


def codec_dir(eight_k: bool) -> Path:
    return artifacts_dir() / ("hevc-8k-experimental" if eight_k else "hevc")


def bundle(directory: Path) -> tuple[str, str]:
    """(manifest digest, base64 zip) in the form the agent's install_video_codec verifies."""
    raw = (directory / "manifest.json").read_bytes()
    manifest = json.loads(raw)
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", raw)
        for name, expected in manifest["files"].items():
            content = (directory / (name + ".txt" if name == "podman.py" else name)).read_bytes()
            if hashlib.sha256(content).hexdigest() != expected:
                raise ValueError(f"{directory.name}: {name} doesn't match its manifest")
            archive.writestr(name, content)
    return hashlib.sha256(raw).hexdigest(), base64.b64encode(data.getvalue()).decode("ascii")


def digest(eight_k: bool) -> str:
    return hashlib.sha256((codec_dir(eight_k) / "manifest.json").read_bytes()).hexdigest()


def describe(status: dict) -> str:
    if not status.get("digest"):
        return "no FramePort video codec (Android's stock decoders)"
    kind = {digest(True): "the 8K video codec", digest(False): "FramePort's normal video codec"}.get(
        status["digest"], "another FramePort video codec")
    return (f"{kind} (revision {status.get('revision')}, {status['digest'][:12]})"
            + (", switched off in FramePort's settings" if status.get("disabled") else ""))


def close_youtube(frame) -> None:
    frame.agent("stop", ensure=False, package=YOUTUBE)


def put_codec(frame, eight_k: bool) -> None:
    """Install the 8K or the normal codec on the Frame (unlinking the active one first, so one of the same revision
    is taken; its files stay until FramePort's next cleanup) and move YouTube's saved codec check aside."""
    wanted, encoded = bundle(codec_dir(eight_k))
    frame.run(f'rm -f "$HOME/{CODEC_LINK}"')
    result = frame.agent("install_video_codec", ensure=False, digest=wanted, bundle=encoded)
    if result.get("digest") != wanted:
        raise RuntimeError(f"the Frame did not take the video codec: {result}")
    frame.run(f'f="$HOME/{MEDIA_CHECK}"; [ ! -e "$f" ] || mv "$f" "$f.before-codec-change-$(date +%Y%m%d%H%M%S)"')


def is_on(frame) -> bool:
    return frame.agent("video_codec_status", ensure=False).get("digest") == digest(True)


def switch(on: bool, target, reporter, codec_only: bool = False) -> str:
    """Turn 8K on or off for YouTube VR on the Frame `target` is connected to (FrameLeptonTarget): the patch and a
    YouTube update (unless codec_only), then the codec. Returns the Frame's codec, described."""
    from . import pipeline
    from .core import library

    if not library.game(YOUTUBE):
        raise RuntimeError("YouTube VR isn't in FramePort's library: add and install it first")
    frame = target.frame
    close_youtube(frame)
    if not codec_only:
        reporter.stage(f"{'Turning on' if on else 'Turning off'} {', '.join(PATCHES)} and updating YouTube VR")
        recipe = library.recipe_from_dict(library.game(YOUTUBE)["recipe"])
        for patch in PATCHES:
            if on:
                recipe.patches.setdefault(patch, {})
                recipe.reasons[patch] = "Enabled by user (YouTube 8K)."
            else:
                recipe.patches.pop(patch, None)
                recipe.reasons.pop(patch, None)
        recipe.source = "user"
        pipeline.set_recipe(YOUTUBE, recipe)
        pipeline.install_game(YOUTUBE, target, reporter)
        close_youtube(frame)  # the install may have started it
    reporter.stage(f"Installing {'the 8K' if on else 'the normal'} video codec")
    put_codec(frame, on)
    return describe(frame.agent("video_codec_status", ensure=False))
