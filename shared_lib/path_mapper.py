"""
shared_lib.path_mapper — Bidirectional regex path mapping engine.

Translates file paths between Plex library paths and Stash scene paths
using user-defined regex rules with capture groups.

Rule field semantics
--------------------
plex_pattern
    A Python ``re`` regex that matches Plex file paths.  Capturing groups
    provide the "payload" (file sub-path, relative segment, etc.) that will
    be transplanted into the Stash path.

    Example: ``^/plex/media/(.*)``

stash_pattern
    A ``re.sub`` *replacement template* that constructs the Stash file path
    from the groups captured by ``plex_pattern``.  Use ``\\1``, ``\\2``, …
    as back-references.

    Example: ``/stash/media/\\1``

Together these two values are fully bidirectional:

* **plex→stash**: match with ``plex_pattern``; substitute groups into
  ``stash_pattern`` template.
* **stash→plex**: derive a match regex from ``stash_pattern`` (replace
  ``\\N`` back-references with ``(.*?)`` capture groups); match the
  derived regex against the Stash path; substitute captured groups back
  into a replacement template derived from ``plex_pattern``.

Usage
-----
::

    from shared_lib.path_mapper import PathMapper, PathRule

    rules = [
        PathRule(
            name="nas",
            plex_pattern=r"^/plex/media/(.*)",
            stash_pattern=r"/stash/media/\\1",
        )
    ]
    mapper = PathMapper(rules)
    stash_path = mapper.plex_to_stash("/plex/media/video.mkv")
    # -> "/stash/media/video.mkv"

    plex_path = mapper.stash_to_plex("/stash/media/video.mkv")
    # -> "/plex/media/video.mkv"

Config via environment variable::

    import os
    mapper = PathMapper.from_env(os.environ.get("PATH_RULES", "[]"))

JSON format — capture group references must use ``\\\\1``, ``\\\\2`` etc.
(double-escaped in JSON so the Python string contains a single backslash)::

    PATH_RULES='[{"name":"nas","plex_pattern":"^/plex/(.*)","stash_pattern":"/stash/\\\\1"}]'
"""
from __future__ import annotations

import json
import logging
import re
from typing import Optional

from pydantic import BaseModel

log = logging.getLogger("shared_lib.path_mapper")

# Matches back-references \\1 … \\9 (or \\10+ for completeness) in a
# replacement template string.
_BACKREF_RE = re.compile(r"\\(\d+)")


def _template_to_match_pattern(template: str) -> str:
    """
    Convert a ``re.sub`` replacement template into a match pattern.

    Each back-reference ``\\N`` in the template becomes a non-greedy
    capturing group ``(.*?)``.  Literal portions of the template are
    ``re.escape``-d so they match exactly.

    The resulting pattern is anchored with ``^`` and ``$`` to ensure a
    full-string match, not just a prefix.

    Example::

        _template_to_match_pattern(r"/stash/media/\\1")
        # -> r"^/stash/media/(.*?)$"
    """
    parts: list[str] = []
    pos = 0
    for m in _BACKREF_RE.finditer(template):
        parts.append(re.escape(template[pos : m.start()]))
        parts.append("(.*?)")
        pos = m.end()
    parts.append(re.escape(template[pos:]))
    return "^" + "".join(parts) + "$"


def _pattern_to_repl_template(pattern: str) -> str:
    """
    Convert a ``re`` match pattern into a ``re.sub`` replacement template.

    Strips leading ``^`` and trailing ``$`` anchors.  Each top-level
    *capturing* group ``(...)`` is replaced by a numbered back-reference
    ``\\1``, ``\\2``, etc.  Non-capturing groups ``(?:...)``, look-ahead
    ``(?=...)``, and look-behind ``(?<=...)`` are left untouched.

    Example::

        _pattern_to_repl_template(r"^/plex/media/(.*)")
        # -> r"/plex/media/\\1"
    """
    # Strip anchors.
    p = pattern
    if p.startswith("^"):
        p = p[1:]
    if p.endswith("$"):
        p = p[:-1]

    result: list[str] = []
    i = 0
    group_num = 0

    while i < len(p):
        ch = p[i]

        if ch == "\\" and i + 1 < len(p):
            # Escaped character — include both chars verbatim.
            result.append(p[i : i + 2])
            i += 2
            continue

        if ch == "(":
            # Check if this is a non-capturing group: (?  character.
            if i + 1 < len(p) and p[i + 1] == "?":
                # Non-capturing — include the opening paren as-is.
                result.append(ch)
                i += 1
                continue

            # Capturing group — find its balanced closing paren.
            group_num += 1
            depth = 1
            j = i + 1
            while j < len(p) and depth > 0:
                if p[j] == "\\" and j + 1 < len(p):
                    j += 2
                    continue
                if p[j] == "(":
                    depth += 1
                elif p[j] == ")":
                    depth -= 1
                j += 1
            # Replace the entire group with a back-reference.
            result.append(f"\\{group_num}")
            i = j
            continue

        result.append(ch)
        i += 1

    return "".join(result)


class PathRule(BaseModel):
    """A single named bidirectional path mapping rule."""

    name: str
    plex_pattern: str   # Regex (with capturing groups) that matches Plex paths
    stash_pattern: str  # ``re.sub`` replacement template (``\\1``, ``\\2``, …) for Stash paths
    case_insensitive: bool = False
    plex_library_root: str = ""
    test_plex_path: str = ""
    test_stash_path: str = ""


def _is_windows_or_unc_pattern(pattern: str) -> bool:
    """Return True if a regex pattern or template targets a Windows drive (C:/...) or UNC (//server/...) path."""
    cleaned = pattern.lstrip("^").replace("\\\\", "/").replace("\\", "/")
    return cleaned.startswith("//") or (
        len(cleaned) >= 2 and cleaned[0].isalpha() and cleaned[1] == ":"
    )


class PathMapper:
    """
    Applies an ordered list of :class:`PathRule` objects to translate paths
    bidirectionally between Plex library paths and Stash scene paths.

    Rules are evaluated in array order — **first match wins**.  Returns
    ``None`` when no rule matches the given path.  Back-slash paths are
    normalised to forward slashes before matching.

    * ``plex_to_stash``: match with compiled ``plex_pattern``; substitute
      into ``stash_pattern`` template.
    * ``stash_to_plex``: match with a derived stash match regex; substitute
      into a derived plex replacement template.
    """

    def __init__(self, rules: list[PathRule]) -> None:
        self._rules = rules
        self._disabled_indices: set[int] = set()

        def _is_ci(r: PathRule) -> bool:
            return (
                r.case_insensitive
                or _is_windows_or_unc_pattern(r.plex_pattern)
                or _is_windows_or_unc_pattern(r.stash_pattern)
            )

        self._case_insensitive: list[bool] = [_is_ci(r) for r in rules]

        def _flags(ci: bool) -> int:
            return re.IGNORECASE if ci else 0

        # plex-side: compiled plex_pattern regex.
        self._plex_compiled: list[re.Pattern[str]] = [
            re.compile(r.plex_pattern, _flags(ci))
            for r, ci in zip(rules, self._case_insensitive)
        ]
        # stash-side: derived match regex from stash_pattern template.
        self._stash_compiled: list[re.Pattern[str]] = [
            re.compile(_template_to_match_pattern(r.stash_pattern), _flags(ci))
            for r, ci in zip(rules, self._case_insensitive)
        ]
        # Reverse substitution templates derived from plex_pattern regexes.
        self._plex_repl_templates: list[str] = [
            _pattern_to_repl_template(r.plex_pattern) for r in rules
        ]

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _normalize(self, path: str) -> str:
        """Replace backslashes with forward slashes."""
        return path.replace("\\", "/")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def plex_to_stash(self, plex_path: str) -> Optional[str]:
        """
        Translate a Plex file path to a Stash file path.

        Returns ``None`` if no rule matches the given path.
        """
        path = self._normalize(plex_path)
        for idx, (rule, plex_re) in enumerate(zip(self._rules, self._plex_compiled)):
            if idx in self._disabled_indices:
                continue
            if plex_re.match(path):
                result = plex_re.sub(rule.stash_pattern, path, count=1)
                log.debug(
                    "path_mapper: plex\u2192stash via rule %r: %r \u2192 %r",
                    rule.name, path, result,
                )
                return result
        log.info("path_mapper: no rule matched plex path %r", path)
        return None

    def stash_to_plex(self, stash_path: str) -> Optional[str]:
        """
        Translate a Stash file path to a Plex file path.

        Returns ``None`` if no rule matches the given path.
        """
        path = self._normalize(stash_path)
        for idx, (rule, stash_re, plex_repl) in enumerate(
            zip(self._rules, self._stash_compiled, self._plex_repl_templates)
        ):
            if idx in self._disabled_indices:
                continue
            if stash_re.match(path):
                result = stash_re.sub(plex_repl, path, count=1)
                log.debug(
                    "path_mapper: stash\u2192plex via rule %r: %r \u2192 %r",
                    rule.name, path, result,
                )
                return result
        log.info("path_mapper: no rule matched stash path %r", path)
        return None

    def validate_rules(self) -> list[str]:
        """
        Validate rules that specify ``test_plex_path`` and/or ``test_stash_path``.

        Checks bidirectional roundtrip for each rule with test paths. Failing
        rules are disabled and a descriptive warning string is returned for each.
        """
        warnings: list[str] = []
        for idx, (rule, plex_re, stash_re, plex_repl, ci) in enumerate(
            zip(
                self._rules,
                self._plex_compiled,
                self._stash_compiled,
                self._plex_repl_templates,
                self._case_insensitive,
            )
        ):
            has_plex = bool(rule.test_plex_path)
            has_stash = bool(rule.test_stash_path)
            if not has_plex and not has_stash:
                continue

            def _eq(a: Optional[str], b: str) -> bool:
                if a is None:
                    return False
                return a.lower() == b.lower() if ci else a == b

            norm_plex = self._normalize(rule.test_plex_path) if has_plex else ""
            norm_stash = self._normalize(rule.test_stash_path) if has_stash else ""

            failed_reason: Optional[str] = None
            if has_plex and has_stash:
                mapped_stash = (
                    plex_re.sub(rule.stash_pattern, norm_plex, count=1)
                    if plex_re.match(norm_plex)
                    else None
                )
                mapped_plex = (
                    stash_re.sub(plex_repl, norm_stash, count=1)
                    if stash_re.match(norm_stash)
                    else None
                )
                if not _eq(mapped_stash, norm_stash):
                    failed_reason = (
                        f"plex->stash produced {mapped_stash!r}, expected {norm_stash!r}"
                    )
                elif not _eq(mapped_plex, norm_plex):
                    failed_reason = (
                        f"stash->plex produced {mapped_plex!r}, expected {norm_plex!r}"
                    )
            elif has_plex:
                mapped_stash = (
                    plex_re.sub(rule.stash_pattern, norm_plex, count=1)
                    if plex_re.match(norm_plex)
                    else None
                )
                roundtrip_plex = (
                    stash_re.sub(plex_repl, mapped_stash, count=1)
                    if mapped_stash is not None and stash_re.match(mapped_stash)
                    else None
                )
                if not _eq(roundtrip_plex, norm_plex):
                    failed_reason = (
                        f"plex->stash->plex roundtrip produced {roundtrip_plex!r}, expected {norm_plex!r}"
                    )
            else:  # has_stash only
                mapped_plex = (
                    stash_re.sub(plex_repl, norm_stash, count=1)
                    if stash_re.match(norm_stash)
                    else None
                )
                roundtrip_stash = (
                    plex_re.sub(rule.stash_pattern, mapped_plex, count=1)
                    if mapped_plex is not None and plex_re.match(mapped_plex)
                    else None
                )
                if not _eq(roundtrip_stash, norm_stash):
                    failed_reason = (
                        f"stash->plex->stash roundtrip produced {roundtrip_stash!r}, expected {norm_stash!r}"
                    )

            if failed_reason is not None:
                self._disabled_indices.add(idx)
                msg = f"PathRule {rule.name!r} disabled: {failed_reason}"
                log.warning(msg)
                warnings.append(msg)

        return warnings

    @classmethod
    def from_env(cls, env_value: str) -> "PathMapper":
        """
        Parse a ``PATH_RULES`` JSON string into a :class:`PathMapper`.

        The JSON value must be an array of rule objects.  Each object must
        have ``name``, ``plex_pattern``, and ``stash_pattern`` keys.
        ``case_insensitive`` is optional (defaults to ``False``).

        Capture group back-references in JSON must be written as ``\\\\1``,
        ``\\\\2``, etc. (double-escaped in JSON so the Python string
        contains a single backslash which ``re.sub`` interprets as a group
        reference).

        Raises:
            json.JSONDecodeError: If *env_value* is not valid JSON.
            pydantic.ValidationError: If any rule dict is missing required
                fields or has invalid values.
        """
        raw: list[dict] = json.loads(env_value)
        rules = [PathRule(**r) for r in raw]
        return cls(rules)
