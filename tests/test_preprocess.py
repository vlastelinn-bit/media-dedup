import numpy as np

from media_dedup.preprocess import auto_crop_borders, preprocess_frame


def _make_textured_patch(h: int, w: int, seed: int = 42) -> np.ndarray:
    rng = np.random.default_rng(seed)
    y = np.linspace(40, 220, h, dtype=np.float32)[:, None]
    x = np.linspace(30, 240, w, dtype=np.float32)[None, :]
    base = 0.5 * y + 0.5 * x + 35.0 * np.sin(x / 7.0) * np.cos(y / 9.0)
    noise = rng.normal(0, 8.0, size=(h, w))
    gray = np.clip(base + noise, 35, 250).astype(np.uint8)
    return np.stack([gray, np.roll(gray, 5, axis=1), np.roll(gray, 3, axis=0)], axis=-1)


def test_preprocess_filters_black_and_uniform_frames() -> None:
    black = np.zeros((240, 320, 3), dtype=np.uint8)
    assert preprocess_frame(black) is None

    noisy_black = np.full((240, 320, 3), 16, dtype=np.uint8)
    noisy_black[::2, ::2] = 19  # YUV limited-range dark noise (std ~ 1.5)
    assert preprocess_frame(noisy_black) is None

    white = np.full((240, 320, 3), 252, dtype=np.uint8)
    assert preprocess_frame(white) is None


def test_auto_crop_removes_top_bottom_letterbox_with_crf_noise() -> None:
    canvas = np.full((360, 640, 3), 14, dtype=np.uint8)  # noisy dark border
    active = _make_textured_patch(200, 640, seed=7)
    canvas[80:280, :] = active

    cropped = auto_crop_borders(canvas)
    # Cropped height should match ~200px (±6px from downsampled proxy rounding)
    assert 192 <= cropped.shape[0] <= 208
    assert cropped.shape[1] == 640


def test_auto_crop_handles_narrow_vertical_pillarbox_inside_16_9() -> None:
    # 9:20 phone clip inside 1920x1080 -> active width = 486px (~25.3% of 1920)
    canvas = np.full((540, 960, 3), 12, dtype=np.uint8)
    active = _make_textured_patch(540, 210, seed=11)  # 21.8% width!
    canvas[:, 375:585] = active

    cropped = auto_crop_borders(canvas)
    assert cropped.shape[0] == 540
    assert 200 <= cropped.shape[1] <= 224


def test_auto_crop_aborts_on_tiny_bright_spot_in_dark_scene() -> None:
    # Dark night scene with one small streetlight (4% x 4% area) -> must NOT crop to tiny dot
    dark_scene = np.full((400, 600, 3), 8, dtype=np.uint8)
    dark_scene[190:210, 290:310] = 240

    cropped = auto_crop_borders(dark_scene)
    assert cropped.shape[:2] == (400, 600)
