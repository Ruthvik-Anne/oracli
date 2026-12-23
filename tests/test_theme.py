from __future__ import annotations

import re

import pytest

from oracli import theme

BACKGROUNDS = {
    "black": (0, 0, 0),
    "campbell": (12, 12, 12),
    "one-half-dark": (40, 44, 52),
    "solarized-dark": (0, 43, 54),
    "powershell-blue": (1, 36, 86),
    "mid-grey": (128, 128, 128),
    "solarized-light": (253, 246, 227),
    "white": (255, 255, 255),
}


def _rgb(value: str) -> theme.RGB:
    return theme.parse_background(value)


def test_contrast_ratio_matches_the_wcag_extremes() -> None:
    assert theme.contrast_ratio((0, 0, 0), (255, 255, 255)) == pytest.approx(21.0)
    assert theme.contrast_ratio((90, 90, 90), (90, 90, 90)) == pytest.approx(1.0)


@pytest.mark.parametrize("name", [n for n in BACKGROUNDS if n != "mid-grey"])
def test_every_text_colour_is_readable_on_its_surface(name: str) -> None:
    background = BACKGROUNDS[name]
    rules = theme.style_rules(background)
    checked = 0
    for key, rule in rules.items():
        colors = re.findall(r"(?<!bg:)(?<![0-9a-f])#[0-9a-f]{6}", rule)
        if not colors or key.startswith("scrollbar"):
            continue
        surface = re.search(r"bg:(#[0-9a-f]{6})", rule)
        if surface:
            under = _rgb(surface.group(1))
        elif key.startswith("completion-"):
            under = _rgb(re.search(r"bg:(#[0-9a-f]{6})", rules["completion-menu"]).group(1))
        else:
            under = background
        assert theme.contrast_ratio(_rgb(colors[-1]), under) >= 4.5, (name, key, rule)
        checked += 1
    assert checked > 20


def test_mid_grey_background_falls_back_to_the_strongest_contrast() -> None:
    color = theme.pick((60, 190, 90), BACKGROUNDS["mid-grey"])
    assert theme.contrast_ratio(color, BACKGROUNDS["mid-grey"]) >= 4.5


def test_hue_is_kept_on_both_light_and_dark() -> None:
    for background in ((12, 12, 12), (255, 255, 255)):
        r, g, b = theme.pick((230, 60, 60), background)
        assert r > g and r > b
        r, g, b = theme.pick((60, 190, 90), background)
        assert g > r and g > b


def test_parse_background_reads_overrides_and_terminal_replies() -> None:
    assert theme.parse_background("light") == theme.LIGHT_DEFAULT
    assert theme.parse_background("#282c34") == (40, 44, 52)
    assert theme.parse_background("\x1b]11;rgb:2828/2c2c/3434\x07\x1b[?61c") == (40, 44, 52)
    assert theme.parse_background("nonsense") is None


def test_detect_background_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ORACLI_BACKGROUND", raising=False)
    monkeypatch.delenv("COLORFGBG", raising=False)
    assert theme.detect_background(query=False) == theme.DARK_DEFAULT
    monkeypatch.setenv("COLORFGBG", "0;15")
    assert theme.detect_background(query=False) == theme.LIGHT_DEFAULT
    monkeypatch.setenv("ORACLI_BACKGROUND", "#101010")
    assert theme.detect_background(query=False) == (16, 16, 16)
