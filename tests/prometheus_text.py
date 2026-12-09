"""An independent reader for the Prometheus text exposition format (v0.0.4).

Extracted from ``tests/test_metrics.py`` (OPS-16) so a second test module can validate
the text a *listener* returns without importing the metrics module under test or a
conftest-heavy file. Behaviour is unchanged.

It is deliberately strict and independent of ``app.observability.metrics``: it
re-derives the escaping rules rather than importing them, so a bug in the renderer
cannot be mirrored here. An unescaped quote or a missing ``# TYPE`` is an error, not a
tolerated variant, because a real scraper is strict too. Raises ``AssertionError``.
"""

import re

METRIC_NAME = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
LABEL_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|NaN|[+-]?Inf)")


def _parse_exposition(body: str) -> dict[str, dict]:
    families: dict[str, dict] = {}

    def unescape(value: str) -> str:
        out, index = [], 0
        while index < len(value):
            char = value[index]
            if char == "\\":
                index += 1
                assert index < len(value), f"dangling backslash in {value!r}"
                escaped = value[index]
                assert escaped in '\\"n', f"invalid escape \\{escaped} in {value!r}"
                out.append({"\\": "\\", '"': '"', "n": "\n"}[escaped])
            elif char == '"':
                raise AssertionError(f"unescaped quote in label value {value!r}")
            else:
                out.append(char)
            index += 1
        return "".join(out)

    for raw in body.splitlines():
        if not raw.strip():
            continue
        if raw.startswith("# HELP "):
            rest = raw[len("# HELP ") :]
            name, _, help_text = rest.partition(" ")
            assert METRIC_NAME.fullmatch(name), f"bad HELP name: {name!r}"
            family = families.setdefault(name, {"help": None, "type": None, "samples": []})
            # The spec allows ONE help line per name in the whole exposition. This
            # assertion is why the renderer merges same-named families: the first
            # version of this parser silently overwrote the duplicate and reported a
            # clean parse of output that repeated `# HELP` 77 times on live data.
            assert family["help"] is None, f"duplicate # HELP for {name}"
            family["help"] = help_text
            continue
        if raw.startswith("# TYPE "):
            rest = raw[len("# TYPE ") :]
            name, _, type_name = rest.partition(" ")
            assert METRIC_NAME.fullmatch(name), f"bad TYPE name: {name!r}"
            assert type_name in {"counter", "gauge", "histogram", "summary"}, (
                f"bad type {type_name!r}"
            )
            family = families.setdefault(name, {"help": None, "type": None, "samples": []})
            assert family["type"] is None, f"duplicate # TYPE for {name}"
            family["type"] = type_name
            continue
        assert not raw.startswith("#"), f"unexpected comment line: {raw!r}"

        name, rest = None, raw
        if "{" in raw:
            name, _, rest = raw.partition("{")
            # Label *values* legitimately contain braces — a route template is
            # `/api/v1/conversations/{conversation_id}` — so the label block ends at
            # the first `}` that is NOT inside a quoted value. Splitting on the first
            # `}` regardless was a parser bug that read a valid line as malformed;
            # it surfaced only in the full suite, once another test had recorded a
            # templated route.
            in_quote, escaped, end = False, False, None
            for index, char in enumerate(rest):
                if escaped:
                    escaped = False
                elif char == "\\" and in_quote:
                    escaped = True
                elif char == '"':
                    in_quote = not in_quote
                elif char == "}" and not in_quote:
                    end = index
                    break
            assert end is not None, f"unterminated label block: {raw!r}"
            labels_part, rest = rest[:end], rest[end + 1 :]
            assert rest.strip() == "" or rest.strip()[0] not in "{}", (
                f"stray brace: {raw!r}"
            )
            labels = {}
            for item in re.finditer(
                r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"', labels_part
            ):
                key = item.group(1)
                assert LABEL_NAME.fullmatch(key), f"bad label name: {key!r}"
                labels[key] = unescape(item.group(2))
            assert labels_part.strip(), f"empty label set: {raw!r}"
            # Every non-space run in the label block must be a whole `name="value"`.
            joined = ",".join(
                f'{m.group(1)}="{m.group(2)}"'
                for m in re.finditer(
                    r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"', labels_part
                )
            )
            assert joined == labels_part, f"malformed label block: {labels_part!r}"
        else:
            name, _, rest = raw.partition(" ")

        assert METRIC_NAME.fullmatch(name), f"bad sample name: {name!r}"
        value_text = rest.strip()
        assert NUMBER.fullmatch(value_text), f"bad sample value: {value_text!r}"

        sample = {"labels": labels if "{" in raw else {}, "value": float(value_text)}
        families.setdefault(name, {"help": None, "type": None, "samples": []})[
            "samples"
        ].append(sample)

    # A family with samples but no TYPE is an exposition-format error, and the
    # check is here rather than in the renderer because it is what a scraper does.
    for name, family in families.items():
        assert family["samples"], f"{name} declares a type but has no samples"
        assert family["type"] is not None, f"{name} has samples but no # TYPE"
        assert family["help"] is not None, f"{name} has samples but no # HELP"
        # Duplicate (name, labels) pairs are the other way an exposition is invalid:
        # a scraper rejects two samples for one series in one scrape.
        seen = set()
        for sample in family["samples"]:
            key = tuple(sorted(sample["labels"].items()))
            assert key not in seen, f"duplicate series {name}{dict(key)}"
            seen.add(key)
    return families


def _series(families: dict[str, dict], name: str, **labels: str) -> float | None:
    """The value of one series, or ``None`` when it was not emitted."""
    family = families.get(name)
    if not family:
        return None
    wanted = dict(labels)
    for sample in family["samples"]:
        if sample["labels"] == wanted:
            return sample["value"]
    return None


def assert_conforms(body: str) -> dict[str, dict]:
    """Parse ``body`` and fail loudly if a real scraper would reject it."""
    families = _parse_exposition(body)
    assert families, "an exposition with no families is not a valid scrape target"
    return families
