from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.judge import check_answer, numbers_in


def test_numbers_are_whole_tokens():
    assert numbers_in("The total is 14,746.50 USD.") == [14746.5]
    assert numbers_in("The Alpine Tent 2P and Trail Backpack 40L, product P100") == []
    assert numbers_in("ordered on 2025-01-08 at 4:51 PM") == []
    assert numbers_in("pitched at -20 degrees; a 7-year plan; rating 4.") == [-20.0, 7.0, 4.0]
    assert numbers_in("碎茶比例超过5%，全额退款；温度保持在5摄氏度") == [5.0, 5.0]


def test_list_numbering_is_not_a_number_of_the_answer():
    listed = "1. PAID: 16\n2. PENDING\n3) CANCELLED"
    assert numbers_in(listed) == [16.0]
    spec = {"numbers": [16, 2], "contains": ["PAID", "PENDING", "CANCELLED"]}
    assert check_answer(spec, listed)["missing_numbers"] == [2]
    assert check_answer(spec, "PAID 16, PENDING 2, CANCELLED 2")["ok"] is True


def test_single_digit_expectation_needs_the_number_itself():
    spec = {"numbers": [7], "contains": ["Alpine Tent"]}
    assert check_answer(spec, "I could not find the warranty of the Alpine Tent 2P (see section 7.1).")["ok"] is False
    assert check_answer(spec, "The Summit Shield warranty lasts 7 years and covers the Alpine Tent 2P.")["ok"] is True


def test_currency_code_glued_to_a_number():
    """A currency code glued to a number: "RMB25,278" is 25278, not 278."""
    assert numbers_in("Total: RMB25,278") == [25278.0]
    assert numbers_in("the sum is 14746.5USD") == [14746.5]
    assert numbers_in("code AB25,278") == []  # not a currency code: nothing, and above all not 278


def test_a_large_number_that_opens_a_line_is_not_list_numbering():
    assert numbers_in("1980. That is the total.") == [1980.0]
    assert numbers_in("12. PENDING") == []
