#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Chart specs of ui.charts and the {% chart %} tag."""

import json
import re

from django.template import Context, Template

from ui.charts import LINE, Chart, Series, with_gaps


def test_spec_pads_x_range_and_keeps_band_aligned():
    chart = Chart(
        LINE, [10, 20], [Series("A", [1, 2])], "A", low=[0, 1], high=[2, 3], x_range=(0, 30)
    )

    spec = chart.spec()

    assert spec["x"] == [0, 10, 20, 30]
    assert spec["series"][0]["values"] == [None, 1, 2, None]
    assert spec["band"] == [[None, 0, 1, None], [None, 2, 3, None]]


def test_with_gaps_breaks_lines_at_long_steps():
    assert with_gaps([0, 1, 2, 10, 11], [[1, 2, 3, 4, 5]]) == (
        [0, 1, 2, 6, 10, 11],
        [[1, 2, 3, None, 4, 5]],
    )
    assert with_gaps([0, 5], [[1, 2]], gap=10) == ([0, 5], [[1, 2]])


def test_with_gaps_adapts_to_cadence_changes():
    fast = [i * 10 for i in range(10)]
    slow = [fast[-1] + (i + 1) * 900 for i in range(6)]
    times = fast + slow
    _, [values] = with_gaps(times, [[1] * len(times)])
    assert None not in values

    with_outage = fast + slow[:3] + [t + 3600 for t in slow[3:]]
    _, [outage_values] = with_gaps(with_outage, [[1] * len(with_outage)])
    assert outage_values.count(None) == 1


def test_chart_tag_escapes_spec_into_attribute():
    chart = Chart(LINE, [1], [Series('<b>"x"</b>', [1])], "Level <script>")

    html = Template('{% load ui %}{% chart chart "fnx-chart-widget" %}').render(
        Context({"chart": chart})
    )

    assert "<script>" not in html and "<b>" not in html
    assert 'class="fnx-chart fnx-chart-line fnx-chart-widget"' in html
    spec = re.search(r'data-ui-chart="([^"]*)"', html).group(1)
    decoded = spec.replace("&quot;", '"').replace("&lt;", "<").replace("&gt;", ">")
    assert json.loads(decoded.replace("&amp;", "&"))["series"][0]["label"] == '<b>"x"</b>'
