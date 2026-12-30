"""Plotly figures for the dashboard. The numbers come from modules/analytics.py.

Plotly draws with floats, so exact amounts are passed in as text for labels and tooltips.
"""

import html
from datetime import date

import plotly.graph_objects as go
from plotly.subplots import make_subplots

from modules.analytics import DECISIONS, CurrencyValue, format_money

BLUE = "#1D4ED8"
INK, MUTED, GRID = "#0F1E3D", "#475569", "#E2E8F0"
# A decision has the same colour in every chart. The three are also distinguishable
# with colour blindness.
DECISION_COLOURS = {"APPROVED": "#16A34A", "REJECTED": "#991B1B", "NEEDS MANUAL REVIEW": "#E8A317"}
DECISION_NAMES = {
    "APPROVED": "Approved", "REJECTED": "Rejected", "NEEDS MANUAL REVIEW": "Needs manual review"
}
CHART_HEIGHT = 300


def _finish(figure: go.Figure, height: int = CHART_HEIGHT, **layout) -> go.Figure:
    """Apply the shared look."""
    figure.update_layout(
        height=height, margin={"l": 8, "r": 8, "t": 8, "b": 8}, font={"color": INK, "size": 13},
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", barcornerradius=4,
        hoverlabel={"bgcolor": "#FFFFFF", "bordercolor": GRID, "font": {"color": INK}},
        legend={"orientation": "h", "yanchor": "top", "y": -0.12, "x": 0.5, "xanchor": "center",
                "title": None, "itemclick": False, "itemdoubleclick": False},
        **layout,
    )
    return figure


def decision_chart(decisions: dict[str, int]) -> go.Figure:
    """Share of invoices by decision."""
    shown = [decision for decision in DECISIONS if decisions[decision]]
    figure = go.Figure(
        go.Pie(
            labels=[DECISION_NAMES[decision] for decision in shown],
            values=[decisions[decision] for decision in shown],
            marker={"colors": [DECISION_COLOURS[decision] for decision in shown],
                    "line": {"color": "#FFFFFF", "width": 2}},
            hole=0.62, sort=False, direction="clockwise", textposition="outside",
            texttemplate="%{value} (%{percent:.0%})", textfont={"color": INK},
            hovertemplate="%{label}<br>Invoices: %{value}<br>Share: %{percent:.1%}<extra></extra>",
        )
    )
    total = sum(decisions.values())
    figure.add_annotation(
        text=f"<b>{total:,}</b><br><span style='font-size:13px'>"
        f"{'invoice' if total == 1 else 'invoices'}</span>",
        showarrow=False, font={"size": 28, "color": INK},
    )
    _finish(figure)
    return figure.update_layout(margin={"l": 48, "r": 48, "t": 32, "b": 8})


def trend_chart(counts: list[tuple[date, int]], monthly: bool) -> go.Figure:
    """Processing runs per day or month."""
    labels = [day.strftime("%b %Y" if monthly else "%d %b %Y") for day, _ in counts]
    highest = max(count for _, count in counts)
    figure = go.Figure(
        go.Bar(
            x=labels, y=[count for _, count in counts], marker_color=BLUE,
            width=min(0.7, 0.05 * len(counts)),  # Keeps a few bars from becoming blocks.
            hovertemplate="%{x}<br>Runs: %{y}<extra></extra>",
        )
    )
    figure.update_xaxes(type="category", nticks=5, tickangle=0, tickfont={"color": MUTED},
                        showgrid=False, linecolor=GRID)
    figure.update_yaxes(rangemode="tozero", tickformat=",d", dtick=1 if highest < 6 else None,
                        gridcolor=GRID, tickfont={"color": MUTED}, title=None)
    return _finish(figure)


def count_chart(counts: list[tuple[str, int]], unit: str) -> go.Figure:
    """Horizontal bars, with the first entry at the top."""
    figure = go.Figure(
        go.Bar(
            x=[count for _, count in counts], y=[html.escape(label) for label, _ in counts],
            orientation="h", marker_color=BLUE, width=0.6,
            text=[f"{count:,}" for _, count in counts], textposition="outside",
            textfont={"color": INK}, cliponaxis=False,
            hovertemplate=f"%{{y}}<br>{unit}: %{{x:,}}<extra></extra>",
        )
    )
    # The numbers are on the bars, so an axis would only repeat them.
    figure.update_xaxes(visible=False, range=[0, max(1, *(count for _, count in counts)) * 1.12])
    figure.update_yaxes(autorange="reversed", showgrid=False, tickfont={"color": INK}, title=None)
    return _finish(figure, height=34 * len(counts) + 16)


def value_chart(values: list[CurrencyValue]) -> go.Figure:
    """One row per currency, each with its own scale: 1 USD and 1 INR are not comparable."""
    figure = make_subplots(rows=len(values), cols=1, vertical_spacing=0.3 / len(values))
    for decision in DECISIONS:
        rows = [(row, value) for row, value in enumerate(values, 1) if decision in value.by_decision]
        for position, (row, value) in enumerate(rows):
            amount = value.by_decision[decision]
            figure.add_bar(
                x=[float(amount)], y=[html.escape(value.currency)], orientation="h", width=0.4,
                marker={"color": DECISION_COLOURS[decision], "line": {"color": "#FFFFFF", "width": 2}},
                name=DECISION_NAMES[decision], legendgroup=decision, showlegend=position == 0,
                hovertemplate=f"{DECISION_NAMES[decision]}<br>{html.escape(value.currency)} "
                f"{format_money(amount)}<extra></extra>",
                row=row, col=1,
            )
    for row, value in enumerate(values, 1):
        # Credit notes are negative and are drawn to the left of zero.
        amounts = [float(amount) for amount in value.by_decision.values()]
        right = sum(amount for amount in amounts if amount > 0)
        left = sum(amount for amount in amounts if amount < 0)
        width = (right - left) or 1
        figure.add_annotation(
            x=right, y=html.escape(value.currency), text=f"<b>{format_money(value.total)}</b>",
            showarrow=False, xanchor="left", xshift=8, font={"color": INK}, row=row, col=1,
        )
        figure.update_xaxes(range=[left, right + width * 0.25], nticks=6, gridcolor=GRID,
                            tickfont={"color": MUTED}, zerolinecolor=GRID, row=row, col=1)
    figure.update_yaxes(tickfont={"color": INK, "size": 14}, showgrid=False)
    height = 90 * len(values) + 60
    _finish(figure, height=height, barmode="relative")
    return figure.update_layout(legend_y=-36 / height)
