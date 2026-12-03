"""
Regression test for the crop aspect-ratio contract on every cropped render.

Bug this pins
-------------
Image crops are stored by an ``ImageRatioField`` locked to a fixed aspect ratio
(e.g. ``Project.cropping`` is 500x300 == 5:3). The admin Cropper.js widget lets
an editor pick a crop box at that ratio, stored as an "x1,y1,x2,y2" string. When
a template renders ``{% thumbnail X.image <W>x<H> box=X.cropping crop %}``,
easy_thumbnails first applies that box (via ``crop_corners``) and THEN, when
``<W>x<H>`` is a *different* aspect ratio, applies a SECOND center-crop to force
the target ratio -- silently trimming the editor's chosen crop.

That second crop is invisible in the admin (the preview only ever shows the
stored box). It shipped twice: the news detail page rendered at 750x350 against
a 5:3 crop and clipped people's heads (fixed in 2.26.1), and the project page's
"Related Projects" sidebar rendered at 160x90 (16:9) against the same 5:3
project crop (#1416).

The durable fix is a rule: **every on-page crop render must use the crop
field's aspect ratio; only the pixel size may vary.** This test pins that rule
by scanning every ``{% thumbnail ... box=... crop %}`` tag in the app templates
and comparing its target size to the ratio declared on the model's crop field.
The ratio is read from the model, so changing a model's crop size also trips
this test.

The scan is deliberately strict: a ``box=`` owner variable it cannot map to a
model, or a size token it cannot resolve, fails the test (with instructions)
rather than being skipped silently.

Intentional exceptions (a single stored crop box genuinely cannot be WYSIWYG at
these ratios) are listed in ``OPEN_GRAPH_SIZE`` and ``ALLOWED_EXCEPTIONS`` with
the reason.
"""

import re
from pathlib import Path

from django.test import SimpleTestCase

from website.models import Award, Banner, News, Person, Photo, Project, Sponsor

# Directory holding this app's templates.
TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"

# Floating-point slack when comparing aspect ratios. Photo's 368x245 render
# (1.502) against its 600x400 crop (1.5) is within this.
ASPECT_TOLERANCE = 0.01

# Template variable that owns the crop box (the part of the ``box=`` expression
# before the last dot) -> the model that declares the crop field. Add new
# template variable names here when a template introduces one.
BOX_OWNER_MODELS = {
    "project": Project,
    "related_project": Project,
    "news_item": News,
    "recent_news_item": News,
    "person": Person,
    "author": Person,
    "member.person": Person,
    "sponsor": Sponsor,
    "award": Award,
    "banner": Banner,
    "image": Photo,
}

# Open Graph / social share card size, exempt for every crop field. 1200x630
# (~1.91:1) is the platform standard; social sites re-crop to ~1.91:1 on their
# end regardless of what we send, so a single stored crop box cannot be WYSIWYG
# for both the page and the social card. True fix would need a dedicated social
# crop.
OPEN_GRAPH_SIZE = (1200, 630)

# (box expression, width, height) renders that intentionally do NOT match the
# crop ratio, each with the reason it is exempt. Keyed by box expression so an
# exemption for one field cannot hide a mismatch on another field at the same
# size.
ALLOWED_EXCEPTIONS = {
    ("recent_news_item.cropping", 50, 50): (
        "Round sidebar avatar chip. The CSS (.news-sidebar-image) forces a "
        "50x50 circle via object-fit:cover + border-radius:full, so the render "
        "is a deliberate decorative crop, not a WYSIWYG content image."
    ),
}

# Matches: {% thumbnail <src> <size> ...rest... %}
# <src> is the first positional arg (e.g. news_item.image); <size> is the next
# token, either a WxH literal (optionally quoted) or a variable such as
# project.get_thumbnail_size_as_str; <rest> is everything up to %}.
THUMBNAIL_TAG_RE = re.compile(
    r"{%\s*thumbnail\s+(?P<src>[\w.]+)\s+(?P<size>\S+)(?P<rest>[^%]*?)%}"
)
BOX_RE = re.compile(r"\bbox=(?P<box>[\w.]+)")
SIZE_LITERAL_RE = re.compile(r"^['\"]?(?P<w>\d+)x(?P<h>\d+)['\"]?$")
SIZE_VARIABLE_RE = re.compile(r"^(?P<owner>[\w.]+)\.get_thumbnail_size_as_str$")


def _parse_size(size_str):
    """Parse a 'WxH' string into an (int, int) tuple, or None if it isn't one."""
    m = SIZE_LITERAL_RE.match(size_str)
    return (int(m.group("w")), int(m.group("h"))) if m else None


class CropAspectRatioTests(SimpleTestCase):
    """Every cropped on-page render must match its crop field's aspect ratio."""

    def _crop_renders(self):
        """
        Scan the app templates for cropped ``{% thumbnail %}`` renders.

        Only tags with both a ``box=`` and a bare ``crop`` flag are included: a
        non-crop render scales-to-fit and leaves the editor's box intact, so it
        cannot trigger the second center-crop.

        Returns:
            (renders, problems): ``renders`` is a list of dicts with keys
            ``template``, ``box``, ``w``, ``h``, ``crop_w``, ``crop_h`` and
            ``tag``; ``problems`` lists tags the scan could not resolve.
        """
        renders, problems = [], []
        for template in sorted(TEMPLATES_DIR.rglob("*.html")):
            text = template.read_text(encoding="utf-8")
            rel = template.relative_to(TEMPLATES_DIR)
            for m in THUMBNAIL_TAG_RE.finditer(text):
                rest = m.group("rest")
                box_match = BOX_RE.search(rest)
                if not box_match:
                    continue  # no crop box -> nothing to keep WYSIWYG
                # Drop the box expression so a field name like "icon_cropping"
                # can't be mistaken for the crop flag.
                if not re.search(r"\bcrop\b", BOX_RE.sub("", rest)):
                    continue  # scale-to-fit, no second crop
                tag = m.group(0).strip()
                box = box_match.group("box")
                owner, _, field_name = box.rpartition(".")

                model = BOX_OWNER_MODELS.get(owner)
                if model is None:
                    problems.append(
                        f"  {rel}: box owner {owner!r} is not in "
                        f"BOX_OWNER_MODELS; add it with its model.\n    {tag}"
                    )
                    continue
                field = model._meta.get_field(field_name)

                size = m.group("size")
                parsed = _parse_size(size)
                if parsed is None:
                    var = SIZE_VARIABLE_RE.match(size)
                    var_model = BOX_OWNER_MODELS.get(var.group("owner")) if var else None
                    if var_model is None:
                        problems.append(
                            f"  {rel}: size {size!r} is neither a WxH literal "
                            "nor <var>.get_thumbnail_size_as_str with <var> in "
                            f"BOX_OWNER_MODELS; teach the scan to resolve it.\n    {tag}"
                        )
                        continue
                    parsed = _parse_size(var_model.get_thumbnail_size_as_str())

                renders.append({
                    "template": rel,
                    "box": box,
                    "w": parsed[0],
                    "h": parsed[1],
                    "crop_w": field.width,
                    "crop_h": field.height,
                    "tag": tag,
                })
        return renders, problems

    def test_scan_resolves_every_cropped_render(self):
        """Fail loudly on any cropped render the scan cannot check."""
        _, problems = self._crop_renders()
        self.assertFalse(
            problems,
            "These cropped thumbnail renders could not be checked:\n"
            + "\n".join(problems),
        )

    def test_scan_finds_known_renders(self):
        """Guard against the regex silently matching nothing (false pass)."""
        renders, _ = self._crop_renders()
        self.assertGreaterEqual(
            len(renders), 25,
            f"Expected about 30 cropped renders, found {len(renders)}. Has the "
            "thumbnail tag regex stopped matching?",
        )
        boxes = {r["box"] for r in renders}
        for box in ("related_project.cropping", "member.person.easter_egg_crop"):
            self.assertIn(box, boxes, f"Expected a render with box={box}.")
        news_sizes = {(r["w"], r["h"]) for r in renders if r["box"] == "news_item.cropping"}
        self.assertIn(
            (750, 450), news_sizes,
            "Expected the news detail render (750x450). If the size changed, "
            "update this test AND confirm it still matches the 5:3 crop ratio. "
            f"Found news sizes: {sorted(news_sizes)}",
        )

    def test_on_page_crop_renders_match_crop_aspect(self):
        renders, _ = self._crop_renders()
        mismatches = []
        for r in renders:
            w, h = r["w"], r["h"]
            if (w, h) == OPEN_GRAPH_SIZE or (r["box"], w, h) in ALLOWED_EXCEPTIONS:
                continue
            aspect = w / h
            crop_aspect = r["crop_w"] / r["crop_h"]
            if abs(aspect - crop_aspect) > ASPECT_TOLERANCE:
                mismatches.append(
                    f"  {r['template']}: {w}x{h} (ratio {aspect:.3f}) != crop "
                    f"ratio {crop_aspect:.3f} ({r['box']} is "
                    f"{r['crop_w']}x{r['crop_h']})\n    {r['tag']}"
                )

        self.assertFalse(
            mismatches,
            "These renders use a crop box but a target size whose aspect ratio "
            "differs from the crop field's. easy_thumbnails will center-crop "
            "the editor's box a second time, trimming its edges. Fix the size "
            "to share the crop ratio, or add it to ALLOWED_EXCEPTIONS with a "
            "reason:\n" + "\n".join(mismatches),
        )
