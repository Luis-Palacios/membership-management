"""Unit tests for report item token conversion, sanitization, and legacy text splitting."""

from __future__ import annotations

import unittest
from typing import TYPE_CHECKING

from membership_management.data.small_groups.report_items import (
    PersonSegment,
    TextSegment,
    segments_to_text,
    split_legacy_text,
    tagged_people,
    text_to_segments,
)

if TYPE_CHECKING:
    from membership_management.data.small_groups.results import PersonKey


class ReportItemTokenTests(unittest.TestCase):
    def test_round_trip_deduplicates_tags_in_first_appearance_order(self) -> None:
        segments = [
            TextSegment("  Pray   for\n"),
            PersonSegment(("member", 12)),
            TextSegment(" and "),
            PersonSegment(("guest", 7)),
            TextSegment(" and again "),
            PersonSegment(("member", 12)),
            TextSegment(" !  "),
        ]
        stored, people = segments_to_text(segments)

        self.assertEqual("Pray for @{member:12} and @{guest:7} and again @{member:12} !", stored)
        self.assertEqual([("member", 12), ("guest", 7)], people)
        self.assertEqual([("member", 12), ("guest", 7)], tagged_people(stored))

        names: dict[PersonKey, str] = {("member", 12): "Ana Perez", ("guest", 7): "Luis Gomez"}
        decoded = text_to_segments(stored, names)
        self.assertEqual(
            [
                TextSegment("Pray for "),
                PersonSegment(("member", 12), "Ana Perez"),
                TextSegment(" and "),
                PersonSegment(("guest", 7), "Luis Gomez"),
                TextSegment(" and again "),
                PersonSegment(("member", 12), "Ana Perez"),
                TextSegment(" !"),
            ],
            decoded,
        )

    def test_neutralizes_literal_and_split_token_text(self) -> None:
        stored, people = segments_to_text(
            [
                TextSegment("Literal @{member:99} and split @{"),
                TextSegment("guest:4}"),
            ]
        )

        self.assertEqual("Literal @ {member:99} and split @ {guest:4}", stored)
        self.assertEqual([], people)
        self.assertEqual([], tagged_people(stored))

    def test_whitespace_only_becomes_empty_string(self) -> None:
        stored, people = segments_to_text([TextSegment("  \n\t  ")])
        self.assertEqual("", stored)
        self.assertEqual([], people)


class SplitLegacyTextTests(unittest.TestCase):
    def test_none_and_blank_lines_return_empty(self) -> None:
        self.assertEqual([], split_legacy_text(None))
        self.assertEqual([], split_legacy_text("  \n\n\t  \n"))

    def test_strips_list_markers_preserves_numbers_and_neutralizes_tokens(self) -> None:
        lines = [
            "- Pray for Ana",
            "* Praise for healing",
            "• Visit Carlos",
            "– Follow up",
            "1. First item",
            "2) Second item",
            "-5 °C tonight",
            "*urgent* request",
            "1.5 hours of prayer",
            "  Fake @{member:3}   tag  ",
        ]
        raw = "\n".join(lines)
        self.assertEqual(
            [
                "Pray for Ana",
                "Praise for healing",
                "Visit Carlos",
                "Follow up",
                "First item",
                "Second item",
                "-5 °C tonight",
                "*urgent* request",
                "1.5 hours of prayer",
                "Fake @ {member:3} tag",
            ],
            split_legacy_text(raw),
        )
