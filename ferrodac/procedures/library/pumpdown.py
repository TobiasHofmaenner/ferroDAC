"""Pump-down time — from the operator's 'pumpdown' tag to the pressure threshold.

Set a tag of kind ``pumpdown`` when the pumps start (or use the chart's right-click
Procedures ▸ Pump-down time at that moment). The procedure follows the chamber
pressure until it falls below the threshold, renders the pressure chart, writes a
short paragraph under the "Pumpdown" heading of the project report and files the
pump-down time as a result tag. If the threshold is not reached within the
timeout, the report says so and the result tag is a warning.
"""

ID = "pumpdown"
TITLE = "Pump-down time"
HEADING = "Pumpdown"
DOC = "README.md"
SINKS = {
    "pressure": {"dtype": "float", "unit": "mbar", "required": True,
                 "label": "Chamber pressure"},
}
PARAMS = {
    "threshold": {"value": 1e-3, "unit": "mbar", "label": "Threshold"},
    "timeout_s": {"value": 3 * 3600, "unit": "s", "label": "Give up after"},
}

from ferrodac.procedures import on_tag  # after the constants: they are read by ast


@on_tag(kind="pumpdown")
def run(ctx, tag):
    threshold = ctx.params["threshold"]
    ctx.status(f"waiting for p < {threshold:g} mbar")
    t_end, p_end = ctx.wait_until("pressure", lambda p: p < threshold,
                                  after=tag.t, timeout=ctx.params["timeout_s"])
    dt_s = t_end - tag.t
    start = ctx.value_at("pressure", tag.t)
    plot = ctx.plot(["pressure"], tag.t - 60, t_end + 60, title=ctx.instance.name,
                    log_y=True, hlines=[threshold], marks=[tag.t, t_end])
    ctx.report(dt_s=dt_s, t_start=tag.t, t_end=t_end, threshold=threshold,
               p_start=start[1] if start else None, p_end=p_end, plot=plot)
    ctx.tag(t_end, f"{ctx.instance.name}: pump-down {dt_s / 60:.1f} min",
            payload={"dt_s": round(dt_s, 1), "p_end": p_end, "threshold": threshold})
