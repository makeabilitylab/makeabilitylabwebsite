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

The scan is deliberately strict: a thumbnail tag it cannot parse, a ``box=``
owner variable it cannot map to a model, or a size token it cannot resolve,
fails the test (with instructions) rather than being skipped silently.
``CropScannerSelfTests`` pins the scanner itself on small hand-written tags.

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

# Any thumbnail tag at all. Every one of these must also match THUMBNAIL_TAG_RE
# (e.g. a filter on the source, or a '%' in the arguments, would not), so a tag
# the strict regex can't read is reported instead of skipped.
ANY_THUMBNAIL_TAG_RE = re.compile(r"{%\s*thumbnail\s")

# Template comments, which never render. {# #} is single-line only in Django.
COMMENT_RE = re.compile(
    r"{#[^\n]*?#}|{%\s*comment\b[^\n]*?%}.*?{%\s*endcomment\s*%}", re.DOTALL
)

# The crop option, bare (``crop``) or with a value (``crop=True``). A trailing
# ``as <var>`` is stripped first so ``as crop`` is not read as the option.
# easy_thumbnails keeps the last of repeated options, so the scan reads the last.
CROP_FLAG_RE = re.compile(r"(?:^|\s)crop(?:=(?P<value>\S+))?(?=\s|$)")
AS_VAR_RE = re.compile(r"\sas\s+\w+\s*$")
FALSY_CROP_VALUES = {"False", "None", "0", "0.0", "''", '""'}


def _parse_size(size_str):
    """Parse a 'WxH' string into an (int, int) tuple, or None if it isn't one."""
    m = SIZE_LITERAL_RE.match(size_str)
    return (int(m.group("w")), int(m.group("h"))) if m else None


def scan_template(rel, text):
    """
    Scan one template's text for cropped ``{% thumbnail %}`` renders.

    Only tags with both a ``box=`` and a truthy ``crop`` option are included:
    a non-crop render scales-to-fit and leaves the editor's box intact, so it
    cannot trigger the second center-crop. Commented-out tags are ignored.

    Args:
        rel: the template path, used only in messages.
        text: the template source.

    Returns:
        (renders, problems): ``renders`` is a list of dicts with keys
        ``template``, ``box``, ``w``, ``h``, ``crop_w``, ``crop_h`` and
        ``tag``; ``problems`` lists tags the scan could not resolve.

    Example:
        >>> scan_template("t.html", "{% thumbnail p.gallery_image '160x96' "
        ...               "box=project.cropping crop %}")[0][0]["w"]
        160
    """
    renders, problems = [], []
    text = COMMENT_RE.sub("", text)

    parsed_starts = {m.start() for m in THUMBNAIL_TAG_RE.finditer(text)}
    for m in ANY_THUMBNAIL_TAG_RE.finditer(text):
        if m.start() not in parsed_starts:
            end = text.find("%}", m.start())
            tag = text[m.start():end + 2] if end != -1 else text[m.start():]
            problems.append(
                f"  {rel}: the scan cannot parse this thumbnail tag; teach "
                f"THUMBNAIL_TAG_RE to read it.\n    {tag}"
            )

    for m in THUMBNAIL_TAG_RE.finditer(text):
        rest = m.group("rest")
        box_match = BOX_RE.search(rest)
        if not box_match:
            continue  # no crop box -> nothing to keep WYSIWYG
        # Drop the box expression (so a field name like "icon_cropping" can't
        # be mistaken for the crop option) and any trailing "as <var>".
        opts = AS_VAR_RE.sub("", BOX_RE.sub("", rest))
        crop = ([None] + list(CROP_FLAG_RE.finditer(opts)))[-1]
        if crop is None or crop.group("value") in FALSY_CROP_VALUES:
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


def is_ratio_mismatch(render):
    """
    True if a render's target size has a different aspect ratio from its crop.

    A 0 axis (``160x0``, ``0x96``) is never a mismatch: easy_thumbnails fills
    it in from the cropped box's own ratio, so there is no second crop.
    """
    if render["w"] == 0 or render["h"] == 0:
        return False
    aspect = render["w"] / render["h"]
    crop_aspect = render["crop_w"] / render["crop_h"]
    return abs(aspect - crop_aspect) > ASPECT_TOLERANCE


def scan_all_templates():
    """Run ``scan_template`` over every app template; returns (renders, problems)."""
    renders, problems = [], []
    for template in sorted(TEMPLATES_DIR.rglob("*.html")):
        r, p = scan_template(
            template.relative_to(TEMPLATES_DIR), template.read_text(encoding="utf-8")
        )
        renders += r
        problems += p
    return renders, problems


class CropAspectRatioTests(SimpleTestCase):
    """Every cropped on-page render must match its crop field's aspect ratio."""

    def test_scan_resolves_every_cropped_render(self):
        """Fail loudly on any cropped render the scan cannot check."""
        _, problems = scan_all_templates()
        self.assertFalse(
            problems,
            "These thumbnail tags could not be checked:\n"
            + "\n".join(problems),
        )

    def test_scan_finds_known_renders(self):
        """Guard against the regex silently matching nothing (false pass)."""
        renders, _ = scan_all_templates()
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
        renders, _ = scan_all_templates()
        mismatches = []
        for r in renders:
            w, h = r["w"], r["h"]
            if (w, h) == OPEN_GRAPH_SIZE or (r["box"], w, h) in ALLOWED_EXCEPTIONS:
                continue
            if is_ratio_mismatch(r):
                mismatches.append(
                    f"  {r['template']}: {w}x{h} (ratio {w / h:.3f}) != crop "
                    f"ratio {r['crop_w'] / r['crop_h']:.3f} ({r['box']} is "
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

    def test_every_allowed_exception_is_used(self):
        """A stale exemption would silently exempt a later render of that field."""
        used = {(r["box"], r["w"], r["h"]) for r in scan_all_templates()[0]}
        for key in ALLOWED_EXCEPTIONS:
            self.assertTrue(
                key in used,
                f"ALLOWED_EXCEPTIONS entry {key} matches no render any more; "
                "remove it.",
            )


class CropScannerSelfTests(SimpleTestCase):
    """The scanner itself, on small hand-written templates."""

    MISMATCH = "{%% thumbnail project.gallery_image %s box=project.cropping %s %%}"

    def scan(self, text):
        return scan_template("probe.html", text)

    def test_unparseable_tag_is_reported_not_skipped(self):
        """A tag the strict regex can't read must be a problem, not a pass."""
        for text in (
            # A filter on the source is valid easy_thumbnails syntax.
            "{% thumbnail project.gallery_image|default:x '160x90' "
            "box=project.cropping crop=True %}",
            # A '%' inside the arguments.
            "{% thumbnail project.gallery_image '160x90' "
            "box=project.cropping crop=\"50%,0%\" %}",
            # No space after "{%": the guard must still see the tag.
            "{%thumbnail project.gallery_image|default:x '160x90' "
            "box=project.cropping crop %}",
        ):
            with self.subTest(text=text):
                renders, problems = self.scan(text)
                self.assertEqual(renders, [])
                self.assertEqual(len(problems), 1, problems)
                self.assertIn("cannot parse", problems[0])

    def test_commented_out_tags_are_ignored(self):
        live = self.MISMATCH % ("'160x90'", "crop")
        for text in (
            "{# " + live + " #}",
            "{% comment %}\n" + live + "\n{% endcomment %}",
            '{% comment "old sidebar" %}' + live + "{% endcomment %}",
            '{% comment "50% width experiment" %}' + live + "{% endcomment %}",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.scan(text), ([], []))

    def test_multi_line_hash_comment_is_not_a_comment(self):
        """Django renders a multi-line {# #} as text, so the tag inside is live."""
        live = self.MISMATCH % ("'160x90'", "crop")
        renders, problems = self.scan("{# note\n" + live + "\n#}")
        self.assertEqual(problems, [])
        self.assertEqual(len(renders), 1)

    def test_falsy_crop_flag_is_not_a_crop(self):
        for flag in ("crop=False", "crop=0", "crop=''", 'crop=""', "as crop",
                     "crop=None", "crop=0.0",
                     # Repeated options: easy_thumbnails keeps the last one.
                     "crop crop=False", "crop=True crop=False"):
            with self.subTest(flag=flag):
                self.assertEqual(self.scan(self.MISMATCH % ("'160x90'", flag)), ([], []))

    def test_truthy_crop_flag_is_a_crop(self):
        for flag in ("crop", "crop=True", 'crop="smart"', "crop upscale=True as t",
                     "crop=False crop", "crop=False crop=True"):
            with self.subTest(flag=flag):
                renders, problems = self.scan(self.MISMATCH % ("'160x90'", flag))
                self.assertEqual(problems, [])
                self.assertEqual(len(renders), 1)
                self.assertTrue(is_ratio_mismatch(renders[0]))

    def test_unmapped_box_owner_is_reported(self):
        renders, problems = self.scan(
            "{% thumbnail rp.gallery_image '160x96' box=rp.cropping crop %}")
        self.assertEqual(renders, [])
        self.assertEqual(len(problems), 1)
        self.assertIn("BOX_OWNER_MODELS", problems[0])

    def test_unresolvable_size_is_reported(self):
        for size in ("thumb_size", "'sidebar'"):
            with self.subTest(size=size):
                renders, problems = self.scan(self.MISMATCH % (size, "crop"))
                self.assertEqual(renders, [])
                self.assertEqual(len(problems), 1)
                self.assertIn("neither a WxH literal", problems[0])

    def test_zero_axis_keeps_the_box_ratio(self):
        """easy_thumbnails fills a 0 axis from the box's own ratio: not a mismatch."""
        for size in ("'160x0'", "'0x96'"):
            with self.subTest(size=size):
                renders, problems = self.scan(self.MISMATCH % (size, "crop"))
                self.assertEqual(problems, [])
                self.assertEqual(len(renders), 1)
                self.assertFalse(is_ratio_mismatch(renders[0]))
